"""The Lab figures M4's load test (C10) is compared with (docs/phase1-m4-spec.md §2 P12, §5).

`loom-m4-acceptance` reads them from the Lab's CSVs, never from numbers in code. The
devstack image carries the three files at their repository paths under `/app`
(`IN_IMAGE_DIR`, the image's checkout root and the driver's `--lab-root` default;
`services/devstack/Dockerfile`, which sets `LOOM_M4_LAB_DIR=/app`); in a checkout, unset,
the directory is the repository root.
"""

from __future__ import annotations

import csv
import os
from pathlib import Path

LAB_DIR_ENV = "LOOM_M4_LAB_DIR"
# Where the image carries them: the driver (loom-m4-acceptance --lab-root) and the
# Dockerfile both name this directory.
IN_IMAGE_DIR = "/app"
# Repository-relative paths, the same under LOOM_M4_LAB_DIR.
LEADERBOARD_8B = "reports/8b-config-sweep-v1/leaderboard.csv"
LEADERBOARD_70B = "reports/70b-h100-v2/leaderboard.csv"
LOAD_SWEEP_70B = "docs/img/data/70b-h100-9f0853d7-load-sweep.csv"
LAB_FILES = (LEADERBOARD_8B, LEADERBOARD_70B, LOAD_SWEEP_70B)
REPO_ROOT = Path(__file__).resolve().parents[4]


def lab_dir() -> Path:
    """`LOOM_M4_LAB_DIR`, else the repository root (a checkout)."""
    raw = os.environ.get(LAB_DIR_ENV)
    return Path(raw) if raw else REPO_ROOT


def lab_path(rel: str) -> Path:
    """One of `LAB_FILES` under `lab_dir()`; FileNotFoundError naming the setting if absent."""
    if rel not in LAB_FILES:
        raise ValueError(f"{rel!r} is not one of the Lab files {LAB_FILES}")
    path = lab_dir() / rel
    if not path.is_file():
        raise FileNotFoundError(f"Lab file {rel} not found under {lab_dir()} ({LAB_DIR_ENV})")
    return path


def lab_rows(rel: str) -> list[dict[str, str]]:
    """The rows of one Lab CSV, as `csv.DictReader` reads them."""
    return csv_rows(lab_path(rel))


def leaderboard_row(rel: str, *, workload: str, config: str) -> dict[str, str]:
    """The one open-loop leaderboard row of `config` on `workload` in a Lab leaderboard (the
    M4 targets: the 8B's `bf16` on `chat-sharegpt`, the 70B's `vllm-tp2-fp8` on
    `fixed-1k-1k`, §5)."""
    return find_row(lab_path(rel), workload=workload, config=config)


def csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def find_row(path: Path, *, workload: str, config: str) -> dict[str, str]:
    """The one open-loop row of `config` on `workload` in the leaderboard CSV at `path`."""
    rows = [
        r
        for r in csv_rows(path)
        if r.get("workload") == workload
        and r.get("config") == config
        and r.get("load_mode") == "open_loop"
    ]
    if len(rows) != 1:
        raise ValueError(f"{path}: {len(rows)} open-loop rows for {config} on {workload}, not 1")
    return rows[0]
