"""`loom-m4-requests` (docs/phase1-m4-spec.md §2 P13, §5 C10): M4's prepared request sets
are the Lab's own requests at the Lab's own times.

Offline: a generated ShareGPT-format file stands in for the 673 MB dataset and the bench's
`SimpleTokenizer` for the models' tokenizers (`build_set`'s `tokenizer`, tests only). The
experiment specs, the registry and the Lab leaderboards are the repository's. The `network`
test builds the 70B set with the real tokenizer at its registry revision.

What ties a set to the Lab run: the load value is the leaderboard row's `goodput_load`; the
seed of repetition r is `derive_seed(exp.seed, workload, value, r)` (what `bench reproduce`
checks, `loom_bench/runner.py`); each repetition's arrivals are the bench's
`poisson(rate, duration_s, default_rng(seed))` and its bodies the bench's `build_requests`
with that seed, plus the `stream` flags `send` adds. These tests rebuild both from the
bench's primitives, not from `prepare_load`, which the builder itself calls.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from loom_bench.experiment import derive_seed, load_experiment
from loom_bench.jobs import TokenizerSpec
from loom_bench.loadgen.arrivals import poisson
from loom_bench.tokenize import SimpleTokenizer
from loom_bench.workloads import build_requests
from loom_bench.workloads.profiles import DatasetDownload
from loom_devstack import m4_lab
from loom_devstack import m4_requests as mr

REPO = m4_lab.REPO_ROOT
SIMPLE = TokenizerSpec(kind="simple")
PHASES = ("8b", "70b")


def sharegpt(n: int = 800) -> bytes:
    """A ShareGPT-format file with `n` usable conversations of varied lengths (the 8B needs
    about 600 per repetition: its rate times 255 s)."""
    convs = []
    for k in range(n):
        convs.append(
            {
                "conversations": [
                    {"from": "human", "value": f"question {k} " + "word " * (5 + k % 40)},
                    {"from": "gpt", "value": "answer " * (10 + k % 30)},
                ]
            }
        )
    return json.dumps(convs).encode()


@pytest.fixture(scope="module")
def dataset(tmp_path_factory: pytest.TempPathFactory) -> Path:
    p = tmp_path_factory.mktemp("sharegpt") / "sg.json"
    p.write_bytes(sharegpt())
    return p


def build(out: Path, dataset: Path, phases: tuple[str, ...] = PHASES) -> dict[str, Any]:
    return mr.build(
        REPO,
        out,
        phases,
        dataset=dataset,
        dataset_sha256=hashlib.sha256(dataset.read_bytes()).hexdigest(),
        tokenizer=SIMPLE,
        source_commit="ab" * 20,
    )


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory, dataset: Path) -> tuple[Path, dict[str, Any]]:
    out = tmp_path_factory.mktemp("sets") / "out"
    return out, build(out, dataset)


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_the_manifest_names_each_set_with_its_sha256_and_sources(
    built: tuple[Path, dict[str, Any]],
) -> None:
    out, manifest = built
    assert sorted(p.name for p in out.iterdir()) == [
        "chat-sharegpt-8b.jsonl",
        "fixed-1k-1k-70b.jsonl",
        "manifest.json",
        "sets.json",
    ]
    assert json.loads((out / "sets.json").read_text()) == manifest
    assert manifest["format"] == mr.FORMAT and manifest["source_commit"] == "ab" * 20
    for phase in PHASES:
        info = manifest["sets"][phase]
        data = (out / info["file"]).read_bytes()
        assert info["sha256"] == hashlib.sha256(data).hexdigest()
        assert info["bytes"] == len(data)
        assert (
            info["requests"] == len(data.splitlines()) == sum(r["requests"] for r in info["reps"])
        )
        assert info["repetitions"] == 3 and [r["rep"] for r in info["reps"]] == [0, 1, 2]
        assert info["tokenizer"] == {"kind": "simple", "repo": None, "revision": None}
    s8, s70 = manifest["sets"]["8b"], manifest["sets"]["70b"]
    assert (s8["model"], s8["workload"], s8["endpoint"], s8["path"]) == (
        "qwen3-8b",
        "chat-sharegpt",
        "chat",
        "/v1/chat/completions",
    )
    assert (s70["model"], s70["workload"], s70["endpoint"], s70["path"]) == (
        "llama-3.3-70b-instruct-fp8",
        "fixed-1k-1k",
        "completions",
        "/v1/completions",
    )
    # §5's windows (qwen3-8b-config-sweep-runpod.yaml, llama-3.3-70b-h100-tp2-runpod.yaml).
    assert (s8["duration_s"], s8["warmup_s"], s8["drain_timeout_s"]) == (255, 45, 60)
    assert (s70["duration_s"], s70["warmup_s"], s70["drain_timeout_s"]) == (180, 30, 90)
    # The Lab rows (§5: 2.213 req/s, 2 req/s) and their cells.
    assert s8["rate_req_s"] == pytest.approx(2.2134, abs=1e-4) and s70["rate_req_s"] == 2.0
    assert s8["experiment"]["config_hash"].startswith("7a203a3f")
    assert s70["experiment"]["config_hash"].startswith("0381825d")
    # The profile hashes the Lab's stored runs recorded, and its seed.
    assert s8["experiment"]["profile_hash"].startswith("334a4848")
    assert s70["experiment"]["profile_hash"].startswith("75c5407f")
    assert s8["experiment"]["seed"] == s70["experiment"]["seed"] == 0
    assert s8["dataset"]["sha256"] and s8["dataset"]["revision"] and s70["dataset"] is None


@pytest.mark.parametrize("phase", PHASES)
def test_each_repetition_is_the_lab_runs_arrivals_and_requests(
    built: tuple[Path, dict[str, Any]], dataset: Path, phase: str
) -> None:
    """Rebuilt from the bench's primitives: the row's load value, the runner's seed, the
    Poisson schedule over the whole window and `build_requests` with that seed."""
    out, manifest = built
    info = manifest["sets"][phase]
    target = mr.TARGETS[phase]
    exp = load_experiment(REPO / target.experiment)
    entry = next(w for w in exp.workloads if w.name == target.workload)
    row = m4_lab.find_row(REPO / target.leaderboard, workload=entry.name, config=target.variant)
    value = float(row["goodput_load"])
    assert info["rate_req_s"] == value
    profile = entry.resolve()
    if phase == "8b":
        profile = profile.model_copy(update={"path": str(dataset)})
    rows = lines(out / info["file"])
    for rep in range(3):
        seed = derive_seed(exp.seed, entry.name, value, rep)
        assert info["reps"][rep]["seed"] == seed
        arrivals = poisson(value, info["duration_s"], np.random.default_rng(seed))
        reqs = build_requests(profile, SimpleTokenizer(), len(arrivals), rng_seed=seed)
        got = [r for r in rows if r["rep"] == rep]
        assert [r["i"] for r in got] == list(range(len(arrivals)))
        assert [r["arrival_s"] for r in got] == [float(a) for a in arrivals]
        assert [r["warmup"] for r in got] == [bool(a < info["warmup_s"]) for a in arrivals]
        assert info["reps"][rep]["measured"] == sum(not r["warmup"] for r in got)
        for r, want in zip(got, reqs, strict=True):
            assert r["request_id"] == want.request_id
            assert r["expected_prompt_tokens"] == want.expected_prompt_tokens
            assert r["max_tokens"] == want.max_tokens
            body = dict(r["body"])
            assert body.pop("model") == info["model"]
            assert body.pop("stream") is True
            assert body.pop("stream_options") == {"include_usage": True}
            if phase == "8b":  # the registry's chat_template_kwargs, as the runner merges them
                assert body.pop("chat_template_kwargs") == {"enable_thinking": False}
            assert body == want.payload


def test_the_bodies_keep_the_profiles_ignore_eos(built: tuple[Path, dict[str, Any]]) -> None:
    """§5: the requests keep the profiles' `ignore_eos` (the gateway allows it)."""
    out, manifest = built
    for phase in PHASES:
        rows = lines(out / manifest["sets"][phase]["file"])
        assert all(r["body"]["ignore_eos"] is True for r in rows)
    r70 = lines(out / manifest["sets"]["70b"]["file"])
    assert all(r["max_tokens"] == 1024 and "prompt" in r["body"] for r in r70)
    r8 = lines(out / manifest["sets"]["8b"]["file"])
    assert all(r["body"]["messages"][-1]["role"] == "user" for r in r8)


def test_a_build_is_a_function_of_its_inputs(
    tmp_path: Path, built: tuple[Path, dict[str, Any]], dataset: Path
) -> None:
    out, manifest = built
    again = build(tmp_path / "again", dataset, ("70b",))
    assert again["sets"]["70b"] == manifest["sets"]["70b"]
    assert (tmp_path / "again" / mr.set_file("70b")).read_bytes() == (
        out / mr.set_file("70b")
    ).read_bytes()


def test_verify_and_load_set(built: tuple[Path, dict[str, Any]]) -> None:
    out, manifest = built
    assert mr.verify(out) == manifest
    s = mr.load_set(out, "70b")
    assert s.info == manifest["sets"]["70b"]
    assert [r.rep for r in s.reps] == [0, 1, 2]
    for r, meta in zip(s.reps, s.info["reps"], strict=True):
        assert r.seed == meta["seed"] and len(r.requests) == len(r.arrivals) == meta["requests"]
        assert r.arrivals == sorted(r.arrivals) and r.arrivals[-1] < s.info["duration_s"]
        assert all(q.endpoint == "completions" for q in r.requests)
        assert all(q.payload["model"] == "llama-3.3-70b-instruct-fp8" for q in r.requests)


@pytest.fixture
def copy_of(built: tuple[Path, dict[str, Any]], tmp_path: Path) -> Iterator[Path]:
    d = tmp_path / "sets"
    shutil.copytree(built[0], d)
    yield d


def test_verify_refuses_a_changed_file(copy_of: Path) -> None:
    p = copy_of / mr.set_file("8b")
    data = bytearray(p.read_bytes())
    data[10] ^= 1
    p.write_bytes(bytes(data))
    with pytest.raises(mr.RequestSetError, match="sha256"):
        mr.verify(copy_of)
    mr.verify(copy_of, ["70b"])  # the other set still verifies
    assert mr.main(["verify", "--dir", str(copy_of)]) == 1


def test_verify_refuses_a_missing_file_and_a_missing_manifest(copy_of: Path) -> None:
    (copy_of / mr.set_file("70b")).unlink()
    with pytest.raises(mr.RequestSetError, match="missing"):
        mr.verify(copy_of)
    (copy_of / "manifest.json").unlink()
    with pytest.raises(mr.RequestSetError, match=r"manifest\.json"):
        mr.verify(copy_of)


def test_verify_refuses_a_changed_sets_document(copy_of: Path) -> None:
    """`sets.json` is checked against `manifest.json` too: a set's file, size or sha256
    edited there (and the file swapped to match) does not verify."""
    doc = json.loads((copy_of / "sets.json").read_text())
    doc["sets"]["70b"]["rate_req_s"] = 3.0
    (copy_of / "sets.json").write_text(json.dumps(doc))
    with pytest.raises(mr.RequestSetError, match="sha256"):
        mr.verify(copy_of, ["70b"])


def test_verify_refuses_a_manifest_that_is_not_a_flat_map(copy_of: Path) -> None:
    (copy_of / "manifest.json").write_text(json.dumps({"format": mr.FORMAT, "sets": {}}))
    with pytest.raises(mr.RequestSetError, match="file name: sha256"):
        mr.verify(copy_of)


# The driver's C0 check of the request sets (branch m4-driver, m4_acceptance.py
# `check_request_sets`, `WORKLOAD`), restated: what `loom-m4-acceptance` relies on.
DRIVER_WORKLOAD = {"8b": "chat-sharegpt", "70b": "fixed-1k-1k", "rehearse": "chat-sharegpt"}


def test_the_layout_is_what_the_drivers_c0_reads(built: tuple[Path, dict[str, Any]]) -> None:
    """`requests/manifest.json` maps each file name to its sha256 (nothing else at its top
    level), every file it names is there with that sha256, and each phase's workload (the
    rehearsal's is the 8B's) has a set whose file name starts with the workload's name."""
    out, _ = built
    manifest = json.loads((out / "manifest.json").read_text())
    assert isinstance(manifest, dict) and manifest
    for name, want in manifest.items():
        assert re.fullmatch(r"[0-9a-f]{64}", want), name
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == want, name
    assert sorted(manifest) == sorted(p.name for p in out.iterdir() if p.name != "manifest.json")
    for phase, workload in DRIVER_WORKLOAD.items():
        assert any(n.startswith(workload) for n in manifest), f"no {workload} set for {phase}"
    for phase, target in mr.TARGETS.items():
        assert target.workload == DRIVER_WORKLOAD[phase]
        assert mr.set_file(phase).startswith(target.workload)


def test_verify_cli_reads_the_requests_dir_setting(
    built: tuple[Path, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(mr.REQUESTS_DIR_ENV, str(built[0]))
    assert mr.requests_dir() == built[0]
    assert mr.main(["verify"]) == 0
    monkeypatch.delenv(mr.REQUESTS_DIR_ENV)
    assert mr.requests_dir() == Path("/var/lib/loom/acceptance/requests")


def test_build_refuses_a_non_empty_out_dir(tmp_path: Path, dataset: Path) -> None:
    (tmp_path / "x").write_text("old")
    with pytest.raises(mr.RequestSetError, match="not empty"):
        build(tmp_path, dataset, ("70b",))


def test_build_refuses_a_dataset_that_is_not_the_pinned_one(tmp_path: Path, dataset: Path) -> None:
    with pytest.raises(mr.RequestSetError, match="pinned"):
        mr.build(REPO, tmp_path / "out", ["8b"], dataset=dataset, tokenizer=SIMPLE)
    with pytest.raises(mr.RequestSetError, match="--dataset or --download"):
        mr.build(REPO, tmp_path / "out2", ["8b"], tokenizer=SIMPLE)


def fake_repo(tmp_path: Path) -> Path:
    """The files `build` reads, copied: the experiment specs, the registry, the Lab CSVs."""
    repo = tmp_path / "repo"
    for t in mr.TARGETS.values():
        for rel in (t.experiment, t.leaderboard):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / rel, repo / rel)
    (repo / "config").mkdir()
    shutil.copyfile(REPO / "config" / "models.yaml", repo / "config" / "models.yaml")
    return repo


def test_build_refuses_when_the_spec_no_longer_expands_to_the_lab_cell(tmp_path: Path) -> None:
    """The cell's config hash must be the Lab row's: a changed registry row (here the 70B's
    engine args) refuses, naming both hashes."""
    repo = fake_repo(tmp_path)
    spec = repo / mr.TARGETS["70b"].experiment
    spec.write_text(
        spec.read_text().replace("gpu_memory_utilization: 0.95", "gpu_memory_utilization: 0.9")
    )
    with pytest.raises(mr.RequestSetError, match="config hash"):
        mr.build(repo, tmp_path / "out", ["70b"], tokenizer=SIMPLE)


def test_build_refuses_another_seed_than_the_labs(tmp_path: Path) -> None:
    repo = fake_repo(tmp_path)
    spec = repo / mr.TARGETS["70b"].experiment
    text = spec.read_text()
    assert "\nseed: 0\n" in text
    spec.write_text(text.replace("\nseed: 0\n", "\nseed: 1\n"))
    with pytest.raises(mr.RequestSetError, match="seed 1, the Lab ran seed 0"):
        mr.build(repo, tmp_path / "out", ["70b"], tokenizer=SIMPLE)


@pytest.mark.parametrize("phase", PHASES)
def test_build_refuses_a_profile_that_is_not_the_labs(
    tmp_path: Path, dataset: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """A profile file, its defaults or the generator changed since the Lab moves the
    profile hash: here the pinned value stands in for the moved one."""
    moved = dataclasses.replace(mr.TARGETS[phase], profile_hash="0" * 64)
    monkeypatch.setitem(mr.TARGETS, phase, moved)
    with pytest.raises(mr.RequestSetError, match="profile hash"):
        build(tmp_path / "out", dataset, (phase,))


def test_the_pins_are_the_stored_runs_profile_hashes() -> None:
    """The values `bench/tests/workloads/test_profile_hashes.py` pins as recorded by the
    Lab's stored runs (chat-sharegpt: 7a8237d0 and the 8B sweep; fixed-1k-1k: 9f0853d7)."""
    text = (REPO / "bench" / "tests" / "workloads" / "test_profile_hashes.py").read_text()
    for target in mr.TARGETS.values():
        assert f'"{target.workload}": "{target.profile_hash}"' in text
        assert target.seed == 0


def test_build_refuses_a_leaderboard_without_the_row(tmp_path: Path) -> None:
    repo = fake_repo(tmp_path)
    board = repo / mr.TARGETS["70b"].leaderboard
    board.write_text(board.read_text().replace(",vllm-tp2-fp8,", ",other,"))
    with pytest.raises(ValueError, match="0 open-loop rows"):
        mr.build(repo, tmp_path / "out", ["70b"], tokenizer=SIMPLE)


def test_build_refuses_an_unknown_phase(tmp_path: Path) -> None:
    with pytest.raises(mr.RequestSetError, match="phases"):
        mr.build(REPO, tmp_path / "out", ["13b"], tokenizer=SIMPLE)


# ---------------------------------------------------------------------------- the dataset

PAYLOAD = b"[]" + b" " * 98


def pin(data: bytes) -> DatasetDownload:
    return DatasetDownload(
        hf_dataset="org/name",
        revision="0" * 40,
        filename="sg.json",
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
    )


def serving(data: bytes, calls: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=data)

    return httpx.MockTransport(handler)


def test_fetch_dataset_downloads_checks_and_reuses(tmp_path: Path) -> None:
    calls: list[str] = []
    p = mr.fetch_dataset(pin(PAYLOAD), tmp_path, transport=serving(PAYLOAD, calls))
    assert p.read_bytes() == PAYLOAD and p == tmp_path / ("0" * 40) / "sg.json"
    assert calls == [pin(PAYLOAD).url]
    again = mr.fetch_dataset(pin(PAYLOAD), tmp_path, transport=serving(PAYLOAD, calls))
    assert again == p and len(calls) == 1, "a cached file with its sha256 is not fetched again"


def test_fetch_dataset_keeps_nothing_that_does_not_match(tmp_path: Path) -> None:
    calls: list[str] = []
    with pytest.raises(mr.RequestSetError, match="pinned"):
        mr.fetch_dataset(pin(PAYLOAD), tmp_path, transport=serving(PAYLOAD[:-1] + b"x", calls))
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_fetch_dataset_reports_an_http_error(tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    with pytest.raises(mr.RequestSetError, match="404"):
        mr.fetch_dataset(pin(PAYLOAD), tmp_path, transport=transport)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_the_8b_reads_the_pinned_chat_sharegpt_download() -> None:
    d = mr.pinned_download(REPO, ["8b", "70b"])
    assert d is not None and d.hf_dataset == "anon8231489123/ShareGPT_Vicuna_unfiltered"
    assert d.sha256 == "35f0e213ce091ed9b9af2a1f0755e9d39f9ccec34ab281cd4ca60d70f6479ba4"
    assert mr.pinned_download(REPO, ["70b"]) is None


@pytest.mark.network
def test_the_70b_set_with_its_real_tokenizer(tmp_path: Path) -> None:
    """The 70B's tokenizer at its registry revision from the Hub: every prompt is the
    profile's 1024 tokens by that tokenizer."""
    from loom_bench.tokenize import HFTokenizer

    m = mr.build(REPO, tmp_path / "out", ["70b"])
    info = m["sets"]["70b"]
    assert info["tokenizer"] == {
        "kind": "hf",
        "repo": "RedHatAI/Llama-3.3-70B-Instruct-FP8-dynamic",
        "revision": "f50dbad2c84590ca17dc51e207c34321b65ff14b",
    }
    assert 2_000_000 < info["bytes"] < 20_000_000, "a few MB"
    tok = HFTokenizer(info["tokenizer"]["repo"], info["tokenizer"]["revision"])
    rows = lines(tmp_path / "out" / info["file"])
    assert all(r["expected_prompt_tokens"] == 1024 for r in rows)
    sample = rows[:: max(1, len(rows) // 20)]
    assert all(tok.count(r["body"]["prompt"]) == 1024 for r in sample)
