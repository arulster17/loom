"""loom-m4-requests: M4's prepared request sets (docs/phase1-m4-spec.md §2 P13, §5 C10).

    loom-m4-requests build --out DIR [--phase 8b|70b ...] [--repo DIR]
                     [--dataset FILE | --download [--cache-dir DIR]] [--source-commit SHA]
    loom-m4-requests verify [--dir DIR]

C10 sends the Lab's own requests at the Lab's own times through the gateway, so its figures
compare with the Lab rows (§5): the 8B's `bf16` on `chat-sharegpt` at 2.213 req/s
(`reports/8b-config-sweep-v1/leaderboard.csv`) and the 70B's `vllm-tp2-fp8` on `fixed-1k-1k`
at 2 req/s (`reports/70b-h100-v2/leaderboard.csv`). `build` makes them where the network is
(the `images` workflow): the ShareGPT file is 673 MB and the bench's reader `json.load`s it
whole (`loom_bench/workloads/sharegpt.py`), too much for the box, and the tokenizers come
from the Hub. The box only reads the result (`loom-deploy apply` places it under
`/var/lib/loom/acceptance/requests/`).

Each set is the Lab's run exactly, rebuilt with the bench's own code: the experiment spec
expanded with the registry (`expand`; the cell's config hash must equal the leaderboard
row's, or `build` refuses), the experiment's seed and the workload's profile hash as the
Lab ran them (`Target.seed`, `Target.profile_hash`: a changed seed, profile file or
generator refuses, as `bench reproduce` warns on a changed profile hash), the row's load
value, and per repetition the seed the runner
derives (`derive_seed(exp.seed, workload, value, rep)`, the one `bench reproduce` checks,
`loom_bench/runner.py`), the `LoadJob` the runner builds and `prepare_load` (`loom_bench/
loadgen/base.py`): the same Poisson arrival offsets and the same request bodies, the
model's `chat_template_kwargs` merged as the runner merges them. Every repetition's
requests are kept: warmup (arrivals before `warmup_s`) and the measured window; drain sends
nothing new.

Files (the interface `loom-m4-acceptance` reads, docs/phase1-m4-spec.md §7 "Layout"):

- `<workload>-<phase>.jsonl` (`chat-sharegpt-8b.jsonl`, `fixed-1k-1k-70b.jsonl`), one line
  per request in send order (repetition, then arrival), `{"rep", "i", "request_id",
  "arrival_s", "warmup", "endpoint", "path", "expected_prompt_tokens", "max_tokens",
  "meta", "body"}`, `body` ready to POST to the gateway (`model` the registry id, `stream`
  and `stream_options.include_usage` as the bench's client sets them);
- `sets.json`: `{"format", "source_commit", "sets": {<phase>: ...}}`, each set's sha256,
  size, counts, seeds, window and sources (experiment, seed, profile hash, Lab row,
  tokenizer and dataset revisions);
- `manifest.json`: a flat `{<file name>: <sha256>}` of every other file (the sets and
  `sets.json`), what the driver's C0 checks.

The output is a function of its inputs: no timestamps, sorted keys.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from loom_bench.client.openai_stream import API_PATHS, Endpoint, PreparedRequest
from loom_bench.experiment import Cell, derive_seed, expand, load_experiment
from loom_bench.jobs import LoadJob, TokenizerSpec
from loom_bench.loadgen.base import OpenLoopPlan, prepare_load
from loom_bench.provenance import config_hash
from loom_bench.records import LoadMode
from loom_bench.registry import load_registry
from loom_bench.workloads.profiles import ChatDatasetProfile, DatasetDownload, WorkloadProfile
from loom_devstack import m4_lab

FORMAT = "loom-m4-requests/1"
MANIFEST = "manifest.json"  # {file name: sha256}
SETS = "sets.json"  # the sets' provenance (FORMAT)
SHA256 = re.compile(r"^[0-9a-f]{64}$")
FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REQUESTS_DIR_ENV = "LOOM_M4_REQUESTS_DIR"
DEFAULT_REQUESTS_DIR = "/var/lib/loom/acceptance/requests"
# The base URL the generator uses on the box (§5: in the compose network, past Caddy).
GATEWAY_BASE_URL = "http://gateway:8080/v1"


@dataclass(frozen=True, slots=True)
class Target:
    """One M4 phase's Lab row: which experiment cell and workload C10 repeats."""

    phase: str
    experiment: str  # repository-relative spec
    variant: str  # the cell (and the leaderboard's `config`)
    workload: str
    leaderboard: str  # repository-relative (loom_devstack.m4_lab)
    # As the Lab ran them: the experiment's seed, and `config_hash` of the resolved workload
    # profile, the `workload.profile_hash` the Lab's stored runs recorded (8B at 8a4bdb15,
    # 70B at 7374a4b6; bench/tests/workloads/test_profile_hashes.py pins the same values).
    seed: int
    profile_hash: str


TARGETS = {
    "8b": Target(
        "8b",
        "bench/experiments/qwen3-8b-config-sweep-runpod.yaml",
        "bf16",
        "chat-sharegpt",
        m4_lab.LEADERBOARD_8B,
        seed=0,
        profile_hash="334a484887e52c9dfe1c416f715a192d7b186c8eec10550b867f82fe4fb457b4",
    ),
    "70b": Target(
        "70b",
        "bench/experiments/llama-3.3-70b-h100-tp2-runpod.yaml",
        "vllm-tp2-fp8",
        "fixed-1k-1k",
        m4_lab.LEADERBOARD_70B,
        seed=0,
        profile_hash="75c5407fe717f2ffcdc83872292afe7dc5bacb51b585f4ea0948f62c8a20500f",
    ),
}


class RequestSetError(Exception):
    """A request set cannot be built, or one on disk does not verify."""


def set_file(phase: str) -> str:
    """`<workload>-<phase>.jsonl`: the driver finds a phase's set by its workload's name."""
    return f"{TARGETS[phase].workload}-{phase}.jsonl"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _line(obj: dict[str, Any]) -> bytes:
    return (
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        + "\n"
    ).encode()


def _cell(cells: Sequence[Cell], variant: str, spec: str) -> Cell:
    found = [c for c in cells if c.variant == variant]
    if len(found) != 1:
        raise RequestSetError(f"{spec}: {len(found)} cells of variant {variant!r}, not 1")
    return found[0]


def _extra_body(cell: Cell, profile: WorkloadProfile) -> dict[str, Any]:
    # The runner's own rule (loom_bench/runner.py `_extra_body`), imported where it lives.
    from loom_bench.runner import _extra_body as runner_extra_body

    return runner_extra_body(cell, profile)


def build_set(
    repo: Path,
    target: Target,
    *,
    dataset: Path | None = None,
    dataset_sha256: str | None = None,
    tokenizer: TokenizerSpec | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """One phase's JSONL and its manifest entry (without the file's own sha256 and size).

    `dataset`: the ShareGPT file for a `chat_dataset` workload, checked against
    `dataset_sha256` (default: the profile's pinned sha256). `tokenizer`: tests only, in
    place of the cell's (the model's tokenizer at its registry revision)."""
    spec_path = repo / target.experiment
    exp = load_experiment(spec_path)
    registry = load_registry(repo / "config" / "models.yaml")
    # Without its quality gate: `expand` only checks the suite (bench/evals, which the
    # devstack image does not carry), and no cell's config hash depends on it.
    cells = expand(exp.model_copy(update={"quality": None}), registry)
    cell = _cell(cells, target.variant, target.experiment)
    entries = [w for w in exp.workloads if w.name == target.workload]
    if len(entries) != 1:
        raise RequestSetError(f"{target.experiment}: no single workload {target.workload!r}")
    entry = entries[0]
    if exp.seed != target.seed:
        raise RequestSetError(
            f"{target.experiment}: seed {exp.seed}, the Lab ran seed {target.seed}: the "
            "requests would not be the Lab's"
        )
    profile_hash = config_hash(entry.resolve())
    if profile_hash != target.profile_hash:
        raise RequestSetError(
            f"{target.workload} resolves to profile hash {profile_hash[:12]}, the Lab ran "
            f"{target.profile_hash[:12]}: the profile changed since the Lab and its requests "
            "would not be the Lab's"
        )
    load = entry.load
    if load.mode is not LoadMode.OPEN_LOOP or load.duration_s is None:
        raise RequestSetError(f"{target.experiment}: {target.workload} is not an open-loop load")
    row = m4_lab.find_row(repo / target.leaderboard, workload=entry.name, config=target.variant)
    if row.get("config_hash") != cell.config_hash:
        raise RequestSetError(
            f"{target.experiment} expands {target.variant} to config hash "
            f"{cell.config_hash[:12]}, the Lab row in {target.leaderboard} is "
            f"{str(row.get('config_hash'))[:12]}: the spec or the registry no longer describes "
            "the Lab's cell"
        )
    try:
        value = float(row["goodput_load"])
    except (KeyError, ValueError):
        raise RequestSetError(f"{target.leaderboard}: the row has no goodput_load") from None

    profile = entry.resolve()
    dataset_doc: dict[str, Any] | None = None
    if isinstance(profile, ChatDatasetProfile):
        if dataset is None:
            raise RequestSetError(
                f"{target.workload} reads a dataset: give --dataset or --download"
            )
        want = dataset_sha256 or (profile.download.sha256 if profile.download else None)
        if want is None:
            raise RequestSetError(f"{target.workload}: no pinned sha256 for its dataset")
        got = sha256_file(dataset)
        if got != want:
            raise RequestSetError(f"{dataset}: sha256 {got} is not the pinned {want}")
        profile = profile.model_copy(update={"path": str(dataset)})
        dl = profile.download
        dataset_doc = {
            "sha256": got,
            "hf_dataset": dl.hf_dataset if dl else None,
            "revision": dl.revision if dl else None,
            "filename": dl.filename if dl else None,
        }
    tok = tokenizer if tokenizer is not None else cell.tokenizer
    extra = _extra_body(cell, profile)

    lines: list[bytes] = []
    reps: list[dict[str, Any]] = []
    endpoints: set[Endpoint] = set()
    for rep in range(exp.repetitions):
        seed = derive_seed(exp.seed, entry.name, value, rep)
        job = LoadJob(
            run_id=f"m4-{target.phase}-rep{rep}",
            base_url=GATEWAY_BASE_URL,
            engine=cell.launch.engine,
            served_model=cell.spec.id,
            workload=profile.model_dump(mode="json"),
            tokenizer=tok,
            mode=load.mode,
            load_value=value,
            arrival=load.arrival_for(value),
            duration_s=load.duration_s,
            warmup_s=load.warmup_s or 0.0,
            request_timeout_s=load.request_timeout_s,
            drain_timeout_s=load.drain_timeout_s,
            max_inflight=load.max_inflight,
            seed=seed,
            extra_body=extra,
        )
        ctx = prepare_load(job)
        plan = ctx.plan
        if not isinstance(plan, OpenLoopPlan):
            raise RequestSetError("prepare_load did not plan an open loop")
        warmup = job.warmup_s
        measured = 0
        for i, (req, offset) in enumerate(zip(ctx.requests, plan.arrivals, strict=True)):
            body = dict(req.payload)
            body["model"] = cell.spec.id
            body["stream"] = True
            body["stream_options"] = {**body.get("stream_options", {}), "include_usage": True}
            in_warmup = bool(offset < warmup)
            measured += not in_warmup
            endpoints.add(req.endpoint)
            lines.append(
                _line(
                    {
                        "rep": rep,
                        "i": i,
                        "request_id": req.request_id,
                        "arrival_s": float(offset),
                        "warmup": in_warmup,
                        "endpoint": req.endpoint,
                        "path": "/v1" + API_PATHS[req.endpoint],
                        "expected_prompt_tokens": req.expected_prompt_tokens,
                        "max_tokens": req.max_tokens,
                        "meta": req.meta,
                        "body": body,
                    }
                )
            )
        n = len(plan.arrivals)
        reps.append({"rep": rep, "seed": seed, "requests": n, "measured": measured})
    if len(endpoints) != 1:
        raise RequestSetError(f"{target.workload}: requests to {sorted(endpoints)}, not one")
    endpoint = endpoints.pop()
    info: dict[str, Any] = {
        "phase": target.phase,
        "file": set_file(target.phase),
        "model": cell.spec.id,
        "endpoint": endpoint,
        "path": "/v1" + API_PATHS[endpoint],
        "workload": entry.name,
        "rate_req_s": value,
        "duration_s": load.duration_s,
        "warmup_s": load.warmup_s or 0.0,
        "drain_timeout_s": load.drain_timeout_s,
        "request_timeout_s": load.request_timeout_s,
        "max_inflight": load.max_inflight,
        "repetitions": exp.repetitions,
        "reps": reps,
        "requests": sum(r["requests"] for r in reps),
        "tokenizer": tok.model_dump(mode="json", exclude={"local_dir"}),
        "dataset": dataset_doc,
        "experiment": {
            "name": exp.name,
            "spec": target.experiment,
            "spec_sha256": sha256_file(spec_path),
            "seed": exp.seed,
            "variant": target.variant,
            "config_hash": cell.config_hash,
            "profile_hash": profile_hash,
        },
        "lab": {
            "leaderboard": target.leaderboard,
            "config": target.variant,
            "goodput_load": row["goodput_load"],
            "reproduce_command": row.get("reproduce_command") or None,
        },
    }
    return b"".join(lines), info


def build(
    repo: Path,
    out: Path,
    phases: Sequence[str],
    *,
    dataset: Path | None = None,
    dataset_sha256: str | None = None,
    tokenizer: TokenizerSpec | None = None,
    source_commit: str | None = None,
) -> dict[str, Any]:
    """Write each phase's `<workload>-<phase>.jsonl`, `sets.json` and `manifest.json` into
    `out` (absent or empty). Returns the sets document (`sets.json`)."""
    if out.exists() and any(out.iterdir()):
        raise RequestSetError(f"{out} is not empty")
    unknown = [p for p in phases if p not in TARGETS]
    if unknown or not phases:
        raise RequestSetError(f"phases must be some of {sorted(TARGETS)}, not {list(phases)}")
    out.mkdir(parents=True, exist_ok=True)
    sets: dict[str, Any] = {}
    for phase in dict.fromkeys(phases):
        data, info = build_set(
            repo,
            TARGETS[phase],
            dataset=dataset,
            dataset_sha256=dataset_sha256,
            tokenizer=tokenizer,
        )
        (out / info["file"]).write_bytes(data)
        info["sha256"] = hashlib.sha256(data).hexdigest()
        info["bytes"] = len(data)
        sets[phase] = info
    doc = {"format": FORMAT, "source_commit": source_commit, "sets": sets}
    sets_bytes = _line(doc)
    (out / SETS).write_bytes(sets_bytes)
    files = {info["file"]: info["sha256"] for info in sets.values()}
    files[SETS] = hashlib.sha256(sets_bytes).hexdigest()
    (out / MANIFEST).write_bytes(_line(files))
    return doc


# ---------------------------------------------------------------------------- reading (the box)


def requests_dir() -> Path:
    """`LOOM_M4_REQUESTS_DIR`, else where `loom-deploy apply` places the sets."""
    return Path(os.environ.get(REQUESTS_DIR_ENV) or DEFAULT_REQUESTS_DIR)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RequestSetError(f"{path}: {e}") from None


def read_manifest(d: Path) -> dict[str, str]:
    """`manifest.json`: `{<file name>: <sha256>}`, naming `sets.json` and at least one set."""
    doc = _read_json(d / MANIFEST)
    if (
        not isinstance(doc, dict)
        or not all(isinstance(v, str) and SHA256.match(v) for v in doc.values())
        or not all(FILE_NAME.match(k) and k != MANIFEST for k in doc)
    ):
        raise RequestSetError(f"{d / MANIFEST} is not a {{file name: sha256}} map")
    if SETS not in doc or len(doc) < 2:
        raise RequestSetError(f"{d / MANIFEST} names no {SETS} or no set")
    return doc


def _check(d: Path, name: str, want: str) -> None:
    path = d / name
    if not path.is_file():
        raise RequestSetError(f"{path} is missing")
    if sha256_file(path) != want:
        raise RequestSetError(f"{path} does not match the manifest's sha256")


def verify(d: Path, phases: Sequence[str] | None = None) -> dict[str, Any]:
    """The sets document (`sets.json`), after checking each file `manifest.json` names (with
    `phases`: `sets.json` and those phases' sets) against its sha256, and each checked set
    against its entry in `sets.json` (C0: "the request sets match their sha256")."""
    manifest = read_manifest(d)
    _check(d, SETS, manifest[SETS])
    doc = _read_json(d / SETS)
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise RequestSetError(f"{d / SETS} is not a {FORMAT} document")
    if not isinstance(doc.get("sets"), dict) or not doc["sets"]:
        raise RequestSetError(f"{d / SETS} names no sets")
    if phases is None:
        for name, want in sorted(manifest.items()):
            _check(d, name, want)
    for phase in phases if phases is not None else list(doc["sets"]):
        info = doc["sets"].get(phase)
        if phase not in TARGETS or not isinstance(info, dict):
            raise RequestSetError(f"{d / SETS} has no set for phase {phase!r}")
        name = str(info.get("file"))
        if name != set_file(phase):
            raise RequestSetError(f"set {phase} names file {name!r}, not {set_file(phase)}")
        if manifest.get(name) != info.get("sha256"):
            raise RequestSetError(f"{d / MANIFEST} and {SETS} disagree on {name}'s sha256")
        _check(d, name, manifest[name])
        if (d / name).stat().st_size != info.get("bytes"):
            raise RequestSetError(f"{d / name} is not the {info.get('bytes')} bytes {SETS} says")
    return doc


@dataclass(frozen=True, slots=True)
class Repetition:
    rep: int
    seed: int
    arrivals: list[float]  # seconds from the window's start, one per request
    requests: list[PreparedRequest]  # `payload` is the ready-to-send body
    warmup: list[bool]


@dataclass(frozen=True, slots=True)
class RequestSet:
    phase: str
    info: dict[str, Any]  # the manifest's entry: window, rate, model, sources
    reps: list[Repetition]


def load_set(d: Path, phase: str) -> RequestSet:
    """One phase's set, verified, as `Repetition`s in send order: `arrivals` and `requests`
    go to `loom_bench.loadgen.native.run_open_loop` as they are."""
    info = verify(d, [phase])["sets"][phase]
    rows: dict[int, list[dict[str, Any]]] = {}
    with (d / info["file"]).open(encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            rows.setdefault(int(row["rep"]), []).append(row)
    reps: list[Repetition] = []
    for meta in info["reps"]:
        got = rows.get(int(meta["rep"]), [])
        if len(got) != meta["requests"]:
            raise RequestSetError(
                f"set {phase} rep {meta['rep']}: {len(got)} requests, the manifest says "
                f"{meta['requests']}"
            )
        reps.append(
            Repetition(
                rep=int(meta["rep"]),
                seed=int(meta["seed"]),
                arrivals=[float(r["arrival_s"]) for r in got],
                requests=[
                    PreparedRequest(
                        request_id=r["request_id"],
                        endpoint=r["endpoint"],
                        payload=r["body"],
                        expected_prompt_tokens=r["expected_prompt_tokens"],
                        max_tokens=r["max_tokens"],
                        meta=r["meta"],
                    )
                    for r in got
                ],
                warmup=[bool(r["warmup"]) for r in got],
            )
        )
    return RequestSet(phase=phase, info=info, reps=reps)


# ---------------------------------------------------------------------------- the dataset


def fetch_dataset(
    download: DatasetDownload, cache: Path, *, transport: httpx.BaseTransport | None = None
) -> Path:
    """The pinned dataset file under `cache` (`<revision>/<filename>`), downloaded when it
    is not there with its sha256, and checked: size and sha256 or nothing is kept.
    `transport`: tests only."""
    dest = cache / download.revision / download.filename
    if dest.is_file() and sha256_file(dest) == download.sha256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    size = 0
    timeout = httpx.Timeout(60.0, read=300.0)
    try:
        with (
            httpx.Client(transport=transport, follow_redirects=True, timeout=timeout) as http,
            http.stream("GET", download.url) as r,
            part.open("wb") as f,
        ):
            r.raise_for_status()
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                h.update(chunk)
                size += len(chunk)
    except httpx.HTTPError as e:
        part.unlink(missing_ok=True)
        raise RequestSetError(f"{download.url}: {e}") from None
    if size != download.size_bytes or h.hexdigest() != download.sha256:
        part.unlink(missing_ok=True)
        raise RequestSetError(
            f"{download.url}: {size} bytes, sha256 {h.hexdigest()}; pinned "
            f"{download.size_bytes} bytes, {download.sha256}"
        )
    os.replace(part, dest)
    return dest


def pinned_download(repo: Path, phases: Sequence[str]) -> DatasetDownload | None:
    """The one pinned dataset the phases' workloads read (None: none reads one)."""
    found: dict[str, DatasetDownload] = {}
    for phase in phases:
        target = TARGETS[phase]
        exp = load_experiment(repo / target.experiment)
        for w in exp.workloads:
            if w.name != target.workload:
                continue
            profile = w.resolve()
            if isinstance(profile, ChatDatasetProfile):
                if profile.download is None:
                    raise RequestSetError(f"{w.name}: its dataset has no pinned download")
                found[profile.download.sha256] = profile.download
    if len(found) > 1:
        raise RequestSetError("the phases read more than one dataset")
    return next(iter(found.values()), None)


# ---------------------------------------------------------------------------- the command line


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loom-m4-requests",
        description="M4's prepared request sets (docs/phase1-m4-spec.md §2 P13).",
    )
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build the request sets (needs the network)")
    b.add_argument("--out", required=True, type=Path, help="output directory (absent or empty)")
    b.add_argument(
        "--phase",
        action="append",
        choices=sorted(TARGETS),
        help="a phase to build (repeatable; default: all)",
    )
    b.add_argument(
        "--repo",
        type=Path,
        default=m4_lab.REPO_ROOT,
        help="the repository checkout (experiment specs, registry, Lab leaderboards)",
    )
    src = b.add_mutually_exclusive_group()
    src.add_argument("--dataset", type=Path, help="the pinned ShareGPT file, already here")
    src.add_argument("--download", action="store_true", help="download the pinned ShareGPT file")
    b.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(os.environ.get("LOOM_DATA_DIR") or ".cache/loom-m4-requests"),
        help="where --download keeps the dataset (default $LOOM_DATA_DIR)",
    )
    b.add_argument("--source-commit", help="the commit the sets are built from (recorded)")
    v = sub.add_parser("verify", help="check a directory's sets against its manifest")
    v.add_argument("--dir", type=Path, default=None, help=f"default ${REQUESTS_DIR_ENV} or "
                   f"{DEFAULT_REQUESTS_DIR}")  # fmt: skip
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "verify":
            d = args.dir or requests_dir()
            doc = verify(d)
            for phase, info in doc["sets"].items():
                print(f"{phase}: {info['file']} {info['requests']} requests, sha256 ok")
            return 0
        phases = args.phase or sorted(TARGETS)
        dataset = args.dataset
        if args.download:
            pin = pinned_download(args.repo, phases)
            if pin is not None:
                dataset = fetch_dataset(pin, args.cache_dir)
        doc = build(args.repo, args.out, phases, dataset=dataset, source_commit=args.source_commit)
        for phase, info in doc["sets"].items():
            print(
                f"{phase}: {info['file']} {info['requests']} requests, {info['bytes']} bytes, "
                f"sha256 {info['sha256']}"
            )
        return 0
    except (RequestSetError, FileNotFoundError, ValueError) as e:
        print(f"loom-m4-requests: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
