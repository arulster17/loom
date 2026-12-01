"""`loom-deploy acceptance --driver m4` and the request sets' placement (docs/phase1-m4-spec.md
§2 P12, P13, §7), against the fakes of `devstack_m3_kit.py` (Linux: the deploy root is
under /dev/shm).

`--driver m4`: `loom-m4-acceptance` with the operator's arguments after `--`, then
`--json /var/lib/loom/acceptance/m4-<phase>.json`; none of M3's options and no m3-p host
half; the container started **detached** (`compose run -d --name <project>-m4-acceptance`),
its log followed (`docker logs -f`), its exit code read (`docker wait`) and passed on, the
container removed. Refused (exit 2, no container started): `-h`/`--help` after `--`,
`--external`, `--json`, no or an unknown subcommand, `run`/`plan` without a phase, a
`rehearse` outside mode m3 or a `run --phase P` outside mode m4-P, another driver's
container still running. The fake `compose run -d` records a container that has already
ended with the configured `run_exit`.

Request sets: a release whose manifest has `acceptance_requests` `{path, files: {name:
sha256}}` (the files in the deploy bundle under that path) gets exactly those files in
`<root>/var/lib/loom/acceptance/requests/`, 0644, after a full apply; a mismatched sha256 or
a missing file refuses the apply before anything is written; a release without sets leaves
no directory; an `--only` apply keeps the current release's.

Readings this file takes: the serving mode a `--driver m4` check sees is the one
`release.json` records, so the m4 modes are set there directly (the apply of an m4 mode is
`test_devstack_m4_deploy_modes.py`'s).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from devstack_m3_kit import (
    Box,
    compose_calls,
    deploy_files,
    deploy_root_base,
    mode,
    option_values,
    runs,
    site,
)

SHA_A = "e5" * 20
SHA_B = "f6" * 20
PROJECT = "loom-unit"
CONTAINER = f"{PROJECT}-m4-acceptance"
M3_OPTIONS = ("--domain", "--release", "--deploy-log", "--admin-email", "--webhook-secret-file")


def ran(proc: Any) -> str:
    out, err = proc.stdout[-3000:], proc.stderr[-3000:]
    return f"exit {proc.returncode}\n--- stdout\n{out}\n--- stderr\n{err}"


def assert_exit(proc: Any, code: int) -> None:
    assert "No module named" not in proc.stderr, ran(proc)
    assert proc.returncode == code, ran(proc)


@pytest.fixture
def box() -> Iterator[Box]:
    b = Box(deploy_root_base(), site_doc=site())
    yield b
    b.close()


def ready(b: Box, serving: str = "m3") -> Box:
    """Release A applied (mode m3); `serving` then recorded in release.json."""
    b.publish(SHA_A)
    proc = b.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT)
    assert proc.returncode == 0, f"applying release A first: {ran(proc)}"
    if serving != "m3":
        p = b.var_lib / "release.json"
        rec = json.loads(p.read_text())
        rec["serving"] = serving
        p.chmod(0o644)
        p.write_text(json.dumps(rec))
    b.docker_cfg = b.load_docker()
    return b


def m4(b: Box, *args: str) -> Any:
    return b.deploy("acceptance", "--driver", "m4", *args, LOOM_DEPLOY_PROJECT=PROJECT)


def docker_words(timeline: list[dict[str, Any]], word: str) -> list[list[str]]:
    return [r["argv"] for r in timeline if r["tool"] == "docker" and r["argv"][:1] == [word]]


def acceptance_runs(timeline: list[dict[str, Any]]) -> list[list[str]]:
    return [rest for _, svc, rest in runs(timeline) if svc == "acceptance"]


def driver_argv(rest: list[str]) -> list[str]:
    assert "loom-m4-acceptance" in rest, f"the acceptance service runs {rest}"
    return rest[rest.index("loom-m4-acceptance") + 1 :]


@pytest.mark.parametrize(
    ("serving", "args", "report"),
    [
        ("m3", ["rehearse"], "m4-rehearse.json"),
        ("m4-8b", ["run", "--phase", "8b", "--other-ip", "198.51.100.7"], "m4-8b.json"),
        ("m4-70b", ["run", "--phase=70b", "--only", "c1,c4"], "m4-70b.json"),
        ("m4-8b", ["plan", "--phase", "8b"], "m4-plan-8b.json"),
        ("m3", ["teardown"], "m4-teardown.json"),
    ],
)
def test_the_m4_driver_runs_detached_with_its_own_arguments(
    box: Box, serving: str, args: list[str], report: str
) -> None:
    ready(box, serving)
    n = len(box.timeline())
    proc = m4(box, "--", *args)
    assert_exit(proc, 0)
    tl = box.timeline()[n:]
    acc = acceptance_runs(tl)
    assert len(acc) == 1, f"acceptance runs: {acc}"
    rest = acc[0]
    before = rest[: rest.index("acceptance")]
    assert "-d" in before, f"not detached: {rest}"
    assert option_values(before, "--name") == [CONTAINER]
    assert "--rm" not in before, "the container is removed after its exit code is read"
    argv = driver_argv(rest)
    assert argv == [*args, "--json", f"/var/lib/loom/acceptance/{report}"]
    for opt in M3_OPTIONS:
        assert not option_values(argv, opt), f"an m3 option reached the m4 driver: {opt}"
    # Followed, waited for, removed: in that order, after the start.
    start = next(i for i, r in enumerate(tl) if r["argv"][-len(argv) :] == argv)
    later = [r["argv"][:2] for r in tl[start + 1 :] if r["tool"] == "docker"]
    assert later[-3:] == [["logs", "-f"], ["wait", CONTAINER], ["rm", CONTAINER]], later
    assert not (box.var_lib / "acceptance" / "host.json").exists(), "an m3-p host half ran"
    assert not [r for r in box.log_records() if r.get("release") == SHA_B]
    assert "docker logs -f " + CONTAINER in proc.stderr, "no hint for following it again"
    for _, opts, _, _ in compose_calls(tl):
        assert option_values(opts, "-p") == [PROJECT]


@pytest.mark.parametrize("code", [1, 3])
def test_the_drivers_exit_code_is_passed_on(box: Box, code: int) -> None:
    ready(box)
    box.docker_cfg["run_exit"] = {"acceptance": code}
    box.docker_cfg["run_log"] = {"acceptance": "C0 refused: the plan crosses the cap\n"}
    box.save_docker()
    proc = m4(box, "--", "rehearse")
    assert_exit(proc, code)
    assert "the plan crosses the cap" in proc.stdout, "the driver's log is not followed"
    assert CONTAINER not in box.load_docker().get("containers", {}), "container not removed"


def test_a_container_that_does_not_start_fails(box: Box) -> None:
    ready(box)
    box.docker_cfg["run_start_exit"] = 1
    box.save_docker()
    n = len(box.timeline())
    proc = m4(box, "--", "rehearse")
    assert_exit(proc, 1)
    assert not docker_words(box.timeline()[n:], "logs")


def test_refused_while_another_driver_runs(box: Box) -> None:
    ready(box)
    box.docker_cfg["containers"] = {CONTAINER: {"service": "acceptance", "status": "running"}}
    box.save_docker()
    n = len(box.timeline())
    proc = m4(box, "--", "rehearse")
    assert_exit(proc, 2)
    assert f"docker logs -f {CONTAINER}" in proc.stderr
    tl = box.timeline()[n:]
    assert not acceptance_runs(tl) and not docker_words(tl, "rm")


def test_an_ended_drivers_container_is_removed_first(box: Box) -> None:
    ready(box)
    box.docker_cfg["containers"] = {
        CONTAINER: {"service": "acceptance", "status": "exited", "exit": 1}
    }
    box.save_docker()
    n = len(box.timeline())
    proc = m4(box, "--", "rehearse")
    assert_exit(proc, 0)
    tl = box.timeline()[n:]
    rm = [i for i, r in enumerate(tl) if r["tool"] == "docker" and r["argv"][:1] == ["rm"]]
    start = next(i for i, r in enumerate(tl) if "loom-m4-acceptance" in r["argv"])
    assert rm and rm[0] < start, "the old container is not removed before the new one starts"


@pytest.mark.parametrize(
    ("serving", "args", "said"),
    [
        ("m4-8b", ["rehearse"], "apply --serving m3"),
        ("m3", ["run", "--phase", "8b"], "apply --serving m4-8b"),
        ("m4-8b", ["run", "--phase", "70b"], "apply --serving m4-70b"),
        ("m4-70b", ["run", "--phase", "8b"], "apply --serving m4-8b"),
    ],
)
def test_a_phase_the_serving_mode_does_not_serve_is_refused(
    box: Box, serving: str, args: list[str], said: str
) -> None:
    ready(box, serving)
    n = len(box.timeline())
    proc = m4(box, "--", *args)
    assert_exit(proc, 2)
    assert said in proc.stderr
    assert not acceptance_runs(box.timeline()[n:])


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["--help"], "loom-m4-acceptance --help"),
        (["run", "--phase", "8b", "-h"], "loom-m4-acceptance --help"),
        (["--external", "--c3-prepare"], "laptop"),
        (["rehearse", "--json", "/tmp/x.json"], "--json"),
        (["rehearse", "--json=/tmp/x.json"], "--json"),
        ([], "subcommand"),
        (["--only", "c1"], "subcommand"),
        (["sweep"], "subcommand"),
        (["run"], "--phase 8b|70b"),
        (["plan", "--phase", "13b"], "--phase 8b|70b"),
    ],
)
def test_arguments_the_m4_path_cannot_run_are_refused(box: Box, args: list[str], said: str) -> None:
    ready(box)
    n = len(box.timeline())
    proc = m4(box, "--", *args) if args else m4(box)
    assert_exit(proc, 2)
    assert said in proc.stderr
    assert not acceptance_runs(box.timeline()[n:])


def test_p4_release_is_the_m3_drivers_only(box: Box) -> None:
    ready(box)
    proc = m4(box, "--p4-release", SHA_B, "--", "rehearse")
    assert_exit(proc, 2)
    assert "--p4-release" in proc.stderr
    proc = box.deploy("acceptance", LOOM_DEPLOY_PROJECT=PROJECT)
    assert_exit(proc, 2)
    assert "--p4-release" in proc.stderr


def test_refused_while_an_apply_is_unfinished(box: Box) -> None:
    ready(box)
    marker = box.var_lib / "apply-in-progress.json"
    marker.write_text(json.dumps({"release": SHA_A, "only": None, "started_at": "x"}))
    n = len(box.timeline())
    proc = m4(box, "--", "rehearse")
    assert_exit(proc, 2)
    assert not acceptance_runs(box.timeline()[n:])


# ---------------------------------------------------------------------------- request sets

REQ_DIR = "acceptance-requests"


def request_files() -> dict[str, bytes]:
    lines = b'{"rep":0,"i":0,"body":{"model":"qwen3-8b"}}\n'
    return {
        "manifest.json": b'{"format":"loom-m4-requests/1","sets":{}}\n',
        "requests-8b.jsonl": lines,
        "requests-70b.jsonl": lines.replace(b"qwen3-8b", b"llama-3.3-70b-instruct-fp8"),
    }


def publish_with_requests(
    b: Box, sha: str, files: dict[str, bytes], shas: dict[str, str] | None = None
) -> None:
    bundle = {**deploy_files(), **{f"{REQ_DIR}/{k}": v for k, v in files.items()}}
    entry = {
        "path": REQ_DIR,
        "files": shas or {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
    }
    b.publish(sha, bundle_files=bundle, manifest_over={"acceptance_requests": entry})


def placed(b: Box) -> dict[str, bytes] | None:
    d = b.var_lib / "acceptance" / "requests"
    if not d.exists():
        return None
    return {p.name: p.read_bytes() for p in d.iterdir()}


def test_a_full_apply_places_the_releases_request_sets(box: Box) -> None:
    files = request_files()
    publish_with_requests(box, SHA_A, files)
    proc = box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT)
    assert_exit(proc, 0)
    assert placed(box) == files
    d = box.var_lib / "acceptance" / "requests"
    assert mode(d) == 0o755
    for name in files:
        assert mode(d / name) == 0o644
    assert not (box.var_lib / "acceptance" / "requests.new").exists()
    assert not (box.var_lib / "acceptance" / "requests.old").exists()


def test_a_new_release_replaces_the_sets_and_one_without_removes_them(box: Box) -> None:
    files = request_files()
    publish_with_requests(box, SHA_A, files)
    assert_exit(box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT), 0)
    fewer = {"manifest.json": b"{}\n", "requests-70b.jsonl": b"[]\n"}
    publish_with_requests(box, SHA_B, fewer)
    assert_exit(box.deploy("apply", "--release", SHA_B, LOOM_DEPLOY_PROJECT=PROJECT), 0)
    assert placed(box) == fewer, "a file of the older set was left behind"
    box.publish(SHA_A)  # republished without sets
    assert_exit(box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT), 0)
    assert placed(box) is None


def test_a_mismatched_sha256_refuses_the_apply_before_anything_is_written(box: Box) -> None:
    files = request_files()
    shas = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    shas["requests-8b.jsonl"] = "0" * 64
    publish_with_requests(box, SHA_A, files, shas)
    proc = box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT)
    assert_exit(proc, 2)
    assert "requests-8b.jsonl" in proc.stderr
    assert placed(box) is None
    assert not (box.run_loom / "compose.env").exists(), "the apply rendered before refusing"


@pytest.mark.parametrize(
    "entry",
    [
        {"path": REQ_DIR, "files": {"requests-9b.jsonl": "0" * 64}},  # not in the bundle
        {"path": "../etc", "files": {"manifest.json": "0" * 64}},
        {"path": REQ_DIR, "files": {"../x": "0" * 64}},
        {"path": REQ_DIR, "files": {}},
        {"files": {"manifest.json": "0" * 64}},
    ],
)
def test_a_bad_entry_refuses_the_apply(box: Box, entry: dict[str, Any]) -> None:
    bundle = {**deploy_files(), **{f"{REQ_DIR}/{k}": v for k, v in request_files().items()}}
    box.publish(SHA_A, bundle_files=bundle, manifest_over={"acceptance_requests": entry})
    proc = box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT)
    assert_exit(proc, 2)
    assert placed(box) is None


def test_an_only_apply_keeps_the_current_releases_sets(box: Box) -> None:
    files = request_files()
    publish_with_requests(box, SHA_A, files)
    assert_exit(box.deploy("apply", "--release", SHA_A, LOOM_DEPLOY_PROJECT=PROJECT), 0)
    box.publish(SHA_A)  # the same release, now without sets: --only must not touch them
    proc = box.deploy("apply", "--release", SHA_A, "--only", "web", LOOM_DEPLOY_PROJECT=PROJECT)
    assert_exit(proc, 0)
    assert placed(box) == files


def test_the_requests_directory_is_inside_the_acceptance_mount() -> None:
    """compose.prod.yml mounts <root>/var/lib/loom/acceptance into `acceptance` at the same
    path, so the driver reads the sets at /var/lib/loom/acceptance/requests (P13)."""
    text = (Path(__file__).resolve().parents[3] / "deploy" / "compose.prod.yml").read_text()
    assert "${LOOM_DEPLOY_ROOT:-}/var/lib/loom/acceptance:/var/lib/loom/acceptance\n" in text
