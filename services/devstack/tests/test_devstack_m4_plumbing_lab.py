"""The Lab CSVs in the devstack image (docs/phase1-m4-spec.md §2 P12, §5): the three files
`loom-m4-acceptance` reads its comparison figures from are copied into the image at their
repository paths under `/app` (the image's checkout root, `m4_lab.IN_IMAGE_DIR`), which
`LOOM_M4_LAB_DIR` names (`loom_devstack.m4_lab`) and where `loom-m4-acceptance --lab-root`
looks by default (the interface between the two, P12);
`.dockerignore` lets exactly these files of `reports/` into the build context.

Read from the Dockerfile and `.dockerignore` as text (no image is built here), and the
`.dockerignore` rule is checked by its last matching line, as Docker reads it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from loom_devstack import m4_lab

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "services" / "devstack" / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
IN_IMAGE = m4_lab.IN_IMAGE_DIR


def test_the_lab_files_exist_in_the_repository() -> None:
    assert m4_lab.REPO_ROOT == ROOT
    for rel in m4_lab.LAB_FILES:
        assert (ROOT / rel).is_file(), rel


def test_the_dockerfile_copies_each_lab_file_under_the_lab_dir() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    copies = re.findall(r"^COPY (\S+) (\S+)$", text, re.M)
    for rel in m4_lab.LAB_FILES:
        assert (rel, f"{IN_IMAGE}/{rel}") in copies, f"the Dockerfile does not copy {rel}"
    assert re.search(rf"^ENV {m4_lab.LAB_DIR_ENV}={IN_IMAGE}$", text, re.M), (
        f"the Dockerfile does not set {m4_lab.LAB_DIR_ENV}={IN_IMAGE}"
    )


def test_the_lab_dir_is_the_images_checkout_root() -> None:
    """The driver reads `<--lab-root>/<repository path>`, `--lab-root` defaulting to `/app`;
    the files sit there because `/app` is the image's WORKDIR and checkout root."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert IN_IMAGE == "/app"
    assert re.search(r"^WORKDIR /app$", text, re.M)
    assert m4_lab.LAB_FILES == (
        "reports/8b-config-sweep-v1/leaderboard.csv",
        "reports/70b-h100-v2/leaderboard.csv",
        "docs/img/data/70b-h100-9f0853d7-load-sweep.csv",
    )


def pattern_re(pat: str) -> re.Pattern[str]:
    """A `.dockerignore` pattern as Docker reads it: anchored at the context root, `**`
    any number of directories, `*` and `?` within one path element."""
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pat.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pat[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pat[i] == "?":
            out, i = out + "[^/]", i + 1
        elif pat[i] == "[":
            j = pat.index("]", i)
            out, i = out + pat[i : j + 1], j + 1
        else:
            out, i = out + re.escape(pat[i]), i + 1
    return re.compile(out)


def ignored(rel: str, patterns: list[str]) -> bool:
    """Docker's rule: the last pattern matching the path or one of its parent directories
    decides; a `!` pattern re-includes."""
    parts = rel.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    result = False
    for raw in patterns:
        neg = raw.startswith("!")
        rx = pattern_re(raw[1:] if neg else raw)
        if any(rx.fullmatch(p) for p in prefixes):
            result = not neg
    return result


def dockerignore() -> list[str]:
    lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    return [x.strip() for x in lines if x.strip() and not x.strip().startswith("#")]


def test_the_dockerignore_lets_the_lab_files_through_and_nothing_else_of_reports() -> None:
    patterns = dockerignore()
    for rel in m4_lab.LAB_FILES:
        assert not ignored(rel, patterns), f".dockerignore keeps {rel} out of the build context"
    for other in (ROOT / "reports").rglob("*"):
        rel = other.relative_to(ROOT).as_posix()
        if other.is_file() and rel not in m4_lab.LAB_FILES:
            assert ignored(rel, patterns), f".dockerignore lets {rel} into the build context"


def test_lab_dir_reads_the_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(m4_lab.LAB_DIR_ENV, raising=False)
    assert m4_lab.lab_dir() == ROOT
    monkeypatch.setenv(m4_lab.LAB_DIR_ENV, str(tmp_path))
    assert m4_lab.lab_dir() == tmp_path
    with pytest.raises(FileNotFoundError, match=m4_lab.LAB_DIR_ENV):
        m4_lab.lab_path(m4_lab.LEADERBOARD_8B)
    with pytest.raises(ValueError, match="not one of the Lab files"):
        m4_lab.lab_path("reports/other.csv")


def test_the_m4_lab_rows_are_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """§5's rows: the 8B's bf16 on chat-sharegpt (2.213 req/s, TTFT p95 339 ms) and the 70B's
    vllm-tp2-fp8 on fixed-1k-1k (2 req/s, TTFT p95 304 ms), with the 70B's load sweep."""
    monkeypatch.delenv(m4_lab.LAB_DIR_ENV, raising=False)
    r8 = m4_lab.leaderboard_row(m4_lab.LEADERBOARD_8B, workload="chat-sharegpt", config="bf16")
    assert float(r8["goodput_load"]) == pytest.approx(2.2134, abs=1e-4)
    assert float(r8["ttft_p95_ms"]) == pytest.approx(338.9, abs=0.1)
    r70 = m4_lab.leaderboard_row(
        m4_lab.LEADERBOARD_70B, workload="fixed-1k-1k", config="vllm-tp2-fp8"
    )
    assert float(r70["goodput_load"]) == 2.0
    assert float(r70["ttft_p95_ms"]) == pytest.approx(304.2, abs=0.1)
    sweep = m4_lab.lab_rows(m4_lab.LOAD_SWEEP_70B)
    point = [
        r
        for r in sweep
        if r["config"] == "vllm-tp2-fp8"
        and r["workload"] == "fixed-1k-1k"
        and r["load_req_s"] == "2"
    ]
    assert len(point) == 1 and point[0]["slo_met"] == "true"
