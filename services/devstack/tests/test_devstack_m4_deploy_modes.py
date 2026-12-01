"""`loom-deploy apply --serving m3|m4-8b|m4-70b` against fakes (docs/phase1-m4-spec.md
§2 P6-P10, §3).

`loom-deploy` runs as on the box (`devstack_m3_kit.Box`: `python -S`, a deploy root under
/dev/shm, fake `aws`, `docker` and `chown`). What a mode renders:

- m3 (the default, and the mode of a box recorded before M4): the release's
  serving.m3.yaml as it is in <root>/run/loom/serving/serving.yaml, and compose.env sets the
  mock backend's three variables; the manager's M4 secrets are never read;
- m4-8b, m4-70b: the release's template with the Elastic IP in its slot, the pod proxy
  bundle the manifest names, compose.env's RunPod set (P8-P10), RUNPOD_API_KEY in
  poolmgr.env (P6), the SSH key (P7) and the lease writer's credentials file (P9) in the
  poolmgr's secrets, 0400;
- release.json records the mode; an apply without --serving keeps it; a switch reads
  serving_pods through the running poolmgr and is refused while a pod is live.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from devstack_m3_kit import (
    ROOT,
    Box,
    chowns,
    compose_calls,
    deploy_root_base,
    mode,
    owner_of,
    read_env_file,
    secret_values,
)
from devstack_m4_kit import (
    BUNDLE_PATH,
    ELASTIC_IP,
    LEASE_BUCKET,
    M4_MODES,
    M4_NAMES,
    M4_SECRETS,
    MOCK,
    m4_site,
    m4_store,
    publish_m4,
    queue_live_pods,
    set_live_pods,
)

SHA_A = "a4" * 20
SHA_B = "b4" * 20
DEPLOY = ROOT / "deploy"
SERVING_NAMES = (*MOCK, *M4_NAMES)


def ran(proc: Any) -> str:
    out, err = proc.stdout[-3000:], proc.stderr[-3000:]
    return f"exit {proc.returncode}\n--- stdout\n{out}\n--- stderr\n{err}"


def ok(box: Box, *args: str, **env: str | None) -> Any:
    proc = box.deploy("apply", "--release", SHA_A, *args, **env)
    assert proc.returncode == 0, ran(proc)
    return proc


def refused(box: Box, *args: str, sha: str = SHA_A, **env: str | None) -> Any:
    proc = box.deploy("apply", "--release", sha, *args, **env)
    assert "No module named" not in proc.stderr, ran(proc)
    assert proc.returncode == 2, ran(proc)
    return proc


@pytest.fixture
def box() -> Iterator[Box]:
    b = Box(deploy_root_base(), store=m4_store(), site_doc=m4_site())
    b.bundle = publish_m4(b, SHA_A)  # type: ignore[attr-defined]
    yield b
    b.close()


def serving_vars(box: Box) -> dict[str, str]:
    env = read_env_file(box.run_loom / "compose.env")
    return {k: v for k, v in env.items() if k in SERVING_NAMES}


def release_json(box: Box) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((box.var_lib / "release.json").read_text())
    return data


def serving_dir(box: Box) -> Path:
    return box.run_loom / "serving"


def poolmgr_secret(box: Box, name: str) -> Path:
    return box.run_loom / "secrets" / "poolmgr" / name


def m4_template(name: str) -> str:
    return (DEPLOY / f"serving.{name}.yaml").read_text()


def execs(box: Box, since: int = 0) -> list[list[str]]:
    return [
        rest for n, _, sub, rest in compose_calls(box.timeline()) if sub == "exec" and n >= since
    ]


def forced_since(box: Box, mark: int) -> set[str]:
    out = set()
    for n, _, sub, rest in compose_calls(box.timeline()):
        if n >= mark and sub == "up" and "--force-recreate" in rest:
            out |= {w for w in rest if not w.startswith("-")}
    return out


# ---------------------------------------------------------------- m3, the default


def test_without_serving_the_mode_is_m3_and_reads_no_m4_secret() -> None:
    """An M3 box (no M4 site keys, no M4 containers) applies as before, in the mode m3."""
    b = Box(deploy_root_base())  # the kit's store and site: M3's
    try:
        b.publish(SHA_A)
        ok(b)
        assert release_json(b).get("serving") == "m3"
        rendered = serving_dir(b) / "serving.yaml"
        assert rendered.read_bytes() == (DEPLOY / "serving.m3.yaml").read_bytes()
        assert mode(rendered) == 0o444 and mode(serving_dir(b)) == 0o755
        assert sorted(p.name for p in serving_dir(b).iterdir()) == ["serving.yaml"]
        assert serving_vars(b) == MOCK, serving_vars(b)
        assert "RUNPOD_API_KEY" not in read_env_file(b.run_loom / "env" / "poolmgr.env")
        for name in ("id_ed25519", "id_ed25519.pub", "aws-credentials"):
            assert not poolmgr_secret(b, name).exists(), f"m3 rendered {name}"
        named = [c for c in b.calls("aws") if any(s in " ".join(c) for s in M4_SECRETS)]
        assert not named, f"m3 read an M4 secret: {named}"
        assert not execs(b), "a first apply checked serving_pods"
    finally:
        b.close()


def test_m3_never_reads_the_m4_secrets_even_when_they_exist(box: Box) -> None:
    ok(box, "--serving", "m3")
    named = [c for c in box.calls("aws") if any(s in " ".join(c) for s in M4_SECRETS)]
    assert not named, named


# ---------------------------------------------------------------- m4-8b, m4-70b


@pytest.mark.parametrize("which", M4_MODES)
def test_an_m4_mode_renders_the_runpod_set(box: Box, which: str) -> None:
    ok(box, "--serving", which)
    assert release_json(box).get("serving") == which
    d = serving_dir(box)
    assert sorted(p.name for p in d.iterdir()) == ["podproxy-bundle.tar", "serving.yaml"]
    want = m4_template(which).replace("__LOOM_ELASTIC_IP__", ELASTIC_IP)
    assert (d / "serving.yaml").read_text() == want
    assert f'["{ELASTIC_IP}/32"]' in want
    assert (d / "podproxy-bundle.tar").read_bytes() == box.bundle  # type: ignore[attr-defined]
    for p in d.iterdir():
        assert mode(p) == 0o444, f"{p.name} mode {oct(mode(p))}"
    assert serving_vars(box) == {
        "LOOM_CLOUD": "runpod",
        "LOOM_POOLMGR_LEASE_BUCKET": LEASE_BUCKET,
        "LOOM_POOLMGR_PROXY_BUNDLE": "/etc/loom/serving/podproxy-bundle.tar",
        "LOOM_POOLMGR_SSH_KEY": "/run/loom/secrets/poolmgr/id_ed25519",
        "AWS_SHARED_CREDENTIALS_FILE": "/run/loom/secrets/poolmgr/aws-credentials",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_EC2_METADATA_DISABLED": "true",
    }, serving_vars(box)


def test_m4_renders_the_managers_secrets_0400_owned_by_its_uid(box: Box) -> None:
    ok(box, "--serving", "m4-8b")
    store = box.store
    env = read_env_file(box.run_loom / "env" / "poolmgr.env")
    assert env.get("RUNPOD_API_KEY") == store["poolmgr-runpod-key"]
    ssh = json.loads(str(store["poolmgr-ssh"]))
    assert poolmgr_secret(box, "id_ed25519").read_text() == ssh["private_key"]
    assert poolmgr_secret(box, "id_ed25519.pub").read_text() == ssh["public_key"] + "\n"
    lease = json.loads(str(store["poolmgr-lease-writer"]))
    assert poolmgr_secret(box, "aws-credentials").read_text() == (
        "[default]\n"
        f"aws_access_key_id = {lease['access_key_id']}\n"
        f"aws_secret_access_key = {lease['secret_access_key']}\n"
    )
    recorded = chowns(box.timeline())
    for name in ("id_ed25519", "id_ed25519.pub", "aws-credentials"):
        p = poolmgr_secret(box, name)
        assert mode(p) == 0o400, f"{name} mode {oct(mode(p))}"
        assert owner_of(p, recorded) == "0:0", f"{name} owner {owner_of(p, recorded)}"
    # Nothing secret on a command line (the gateway's other env files keep theirs out too).
    argv = box.all_argv()
    for v in secret_values({n: store[n] for n in M4_SECRETS}):
        assert v not in argv, "an M4 secret value is on a command line"


def test_compose_runs_without_the_serving_variables_in_its_environment(box: Box) -> None:
    """compose prefers its own environment to compose.env: loom-deploy drops them."""
    ok(box, "--serving", "m4-8b", LOOM_CLOUD="local", AWS_DEFAULT_REGION="eu-west-3")
    calls = [r for r in box.timeline() if r["tool"] == "docker" and r["argv"][:1] == ["compose"]]
    assert calls, "no docker compose call"
    leaked = {n for r in calls for n in r.get("serving_env", [])}
    assert not leaked, f"docker compose ran with {sorted(leaked)} in its environment"


# ---------------------------------------------------------------- refusals


def assert_nothing_rendered(box: Box) -> None:
    assert not (box.run_loom / "compose.env").exists(), "a refused apply wrote compose.env"
    assert not serving_dir(box).exists(), "a refused apply wrote the serving directory"
    assert not (box.var_lib / "release.json").exists(), "a refused apply recorded a release"


@pytest.mark.parametrize(
    ("over", "words"),
    [
        ({"elastic_ip": None}, "elastic_ip"),
        ({"elastic_ip": "10.0.0.5"}, "elastic_ip"),
        ({"elastic_ip": "not-an-ip"}, "elastic_ip"),
        ({"lease_bucket": None}, "lease_bucket"),
        ({"lease_bucket": "Bad_Bucket"}, "lease_bucket"),
    ],
)
def test_m4_needs_the_m4_site_keys(box: Box, over: dict[str, Any], words: str) -> None:
    box.set_site(m4_site(**over))
    proc = refused(box, "--serving", "m4-8b")
    assert words in proc.stderr, ran(proc)
    assert_nothing_rendered(box)


@pytest.mark.parametrize("name", M4_SECRETS)
def test_m4_refuses_a_missing_m4_secret_naming_it(box: Box, name: str) -> None:
    box.store[name] = None
    box.save_store()
    proc = refused(box, "--serving", "m4-70b")
    assert f"loom/platform/{name}" in proc.stderr, ran(proc)
    assert_nothing_rendered(box)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("poolmgr-runpod-key", "two words"),
        ("poolmgr-ssh", json.dumps({"private_key": "x", "public_key": "ssh-ed25519 AAAA"})),
        ("poolmgr-lease-writer", json.dumps({"access_key_id": "x", "secret_access_key": "y"})),
    ],
)
def test_m4_refuses_a_malformed_m4_secret_without_its_value(
    box: Box, name: str, value: str
) -> None:
    box.store[name] = value
    box.save_store()
    proc = refused(box, "--serving", "m4-8b")
    assert f"loom/platform/{name}" in proc.stderr, ran(proc)
    assert value not in proc.stderr + proc.stdout
    assert_nothing_rendered(box)


def test_m4_refuses_an_ssh_key_whose_public_half_is_another(box: Box) -> None:
    other = json.loads(str(m4_store()["poolmgr-ssh"]))
    mine = json.loads(str(box.store["poolmgr-ssh"]))
    box.store["poolmgr-ssh"] = json.dumps(
        {"private_key": mine["private_key"], "public_key": other["public_key"]}
    )
    box.save_store()
    proc = refused(box, "--serving", "m4-8b")
    assert "poolmgr-ssh" in proc.stderr, ran(proc)


def test_m4_refuses_a_release_without_a_pod_proxy_bundle(box: Box) -> None:
    box.publish(SHA_B)  # the M3 workflow's release: no podproxy_bundle
    proc = refused(box, "--serving", "m4-8b", sha=SHA_B)
    assert "pod proxy bundle" in proc.stderr, ran(proc)
    assert_nothing_rendered(box)


def test_m4_refuses_a_bundle_that_does_not_match_its_sha256(box: Box) -> None:
    publish_m4(
        box, SHA_B, manifest_over={"podproxy_bundle": {"path": BUNDLE_PATH, "sha256": "0" * 64}}
    )
    proc = refused(box, "--serving", "m4-8b", sha=SHA_B)
    assert "sha256" in proc.stderr, ran(proc)
    assert_nothing_rendered(box)


def test_m4_refuses_a_template_without_the_elastic_ip_slot(box: Box) -> None:
    text = m4_template("m4-8b").replace("__LOOM_ELASTIC_IP__", "198.51.100.7")
    publish_m4(box, SHA_B, files_over={"serving.m4-8b.yaml": text.encode()})
    proc = refused(box, "--serving", "m4-8b", sha=SHA_B)
    assert "__LOOM_ELASTIC_IP__" in proc.stderr, ran(proc)
    assert_nothing_rendered(box)


def test_an_unknown_mode_is_a_usage_error(box: Box) -> None:
    proc = box.deploy("apply", "--release", SHA_A, "--serving", "m4-405b")
    assert proc.returncode == 2 and "invalid choice" in proc.stderr, ran(proc)


# ---------------------------------------------------------------- switching modes


def test_a_switch_reads_serving_pods_and_is_refused_while_a_pod_is_live(box: Box) -> None:
    ok(box)
    before = (box.run_loom / "compose.env").read_text()
    set_live_pods(box, [["qwen3-8b", "pod-abc123", "ready"]])
    mark = len(box.timeline())
    proc = refused(box, "--serving", "m4-8b")
    assert "pod-abc123" in proc.stderr and "loom-poolmgr stop" in proc.stderr, ran(proc)
    calls = execs(box, mark)
    assert len(calls) == 1, calls
    assert calls[0][:4] == ["-T", "poolmgr", "python", "-c"], calls[0]
    assert "serving_pods" in calls[0][4] and "state <> 'terminated'" in calls[0][4]
    assert release_json(box).get("serving") == "m3"
    assert (box.run_loom / "compose.env").read_text() == before, "a refused switch rendered"


def test_a_switch_with_no_live_pod_recreates_gateway_and_poolmgr(box: Box) -> None:
    ok(box)
    set_live_pods(box, [])
    mark = len(box.timeline())
    ok(box, "--serving", "m4-8b")
    assert release_json(box).get("serving") == "m4-8b"
    assert {"gateway", "poolmgr"} <= forced_since(box, mark)
    # Back to m3 (spec §3 step 4): the bundle and the manager's M4 files go.
    mark = len(box.timeline())
    ok(box, "--serving", "m3")
    assert release_json(box).get("serving") == "m3"
    assert sorted(p.name for p in serving_dir(box).iterdir()) == ["serving.yaml"]
    for name in ("id_ed25519", "id_ed25519.pub", "aws-credentials"):
        assert not poolmgr_secret(box, name).exists(), f"{name} left after the switch to m3"
    assert "RUNPOD_API_KEY" not in read_env_file(box.run_loom / "env" / "poolmgr.env")
    assert serving_vars(box) == MOCK
    assert {"gateway", "poolmgr"} <= forced_since(box, mark)


def test_the_same_mode_reads_no_pods_and_recreates_neither(box: Box) -> None:
    ok(box, "--serving", "m4-8b")
    mark = len(box.timeline())
    ok(box)  # no --serving: the recorded m4-8b
    assert release_json(box).get("serving") == "m4-8b"
    assert not execs(box, mark), "an apply in the same mode checked serving_pods"
    assert not {"gateway", "poolmgr"} & forced_since(box, mark)


def test_a_switch_that_cannot_read_serving_pods_is_refused(box: Box) -> None:
    ok(box)
    set_live_pods(box, None, exit_code=1)
    proc = refused(box, "--serving", "m4-70b")
    assert "cannot check serving_pods" in proc.stderr, ran(proc)
    assert "--force-serving-switch" in proc.stderr


def test_force_serving_switch_goes_on_when_serving_pods_cannot_be_read(box: Box) -> None:
    ok(box)
    set_live_pods(box, None, exit_code=1)
    mark = len(box.timeline())
    proc = ok(box, "--serving", "m4-70b", "--force-serving-switch")
    assert "--force-serving-switch" in proc.stderr and "cannot check" in proc.stderr
    assert execs(box, mark), "--force-serving-switch did not try the read"
    assert release_json(box).get("serving") == "m4-70b"


def test_force_serving_switch_is_still_refused_while_a_pod_is_live(box: Box) -> None:
    """The override covers a read that cannot be made, never rows the read shows: a live
    RunPod pod must not be left to a manager of another mode."""
    ok(box, "--serving", "m4-8b")
    before = (box.run_loom / "compose.env").read_text()
    set_live_pods(box, [["qwen3-8b", "pod-paid", "ready"]])
    proc = refused(box, "--serving", "m3", "--force-serving-switch")
    assert "pod-paid" in proc.stderr, ran(proc)
    assert release_json(box).get("serving") == "m4-8b"
    assert (box.run_loom / "compose.env").read_text() == before, "a refused switch rendered"


def test_a_switch_reads_serving_pods_again_just_before_the_update(box: Box) -> None:
    """A wake during the fetch, pull or migration may start a pod after the first read:
    the second read, after the migration, stops the switch before any service changes."""
    ok(box)
    queue_live_pods(box, [], [["qwen3-8b", "pod-late", "creating"]])
    mark = len(box.timeline())
    proc = box.deploy("apply", "--release", SHA_A, "--serving", "m4-8b")
    assert proc.returncode == 1, ran(proc)
    assert "pod-late" in proc.stderr and "read again" in proc.stderr, ran(proc)
    assert "--serving m3" in proc.stderr, ran(proc)
    assert len(execs(box, mark)) == 2, execs(box, mark)
    subs = [sub for n, _, sub, _ in compose_calls(box.timeline()) if n >= mark]
    assert "run" in subs, "the second read came before the migration"
    assert subs.index("run") < max(i for i, sub in enumerate(subs) if sub == "exec")
    assert "up" not in subs, "a service was updated after the second read found a pod"
    assert release_json(box).get("serving") == "m3"
    assert not (box.var_lib / "apply-in-progress.json").exists()
    # Both reads empty: the switch goes through, after two reads.
    queue_live_pods(box, [], [])
    set_live_pods(box, [])
    mark = len(box.timeline())
    ok(box, "--serving", "m4-8b")
    assert len(execs(box, mark)) == 2, execs(box, mark)
    assert release_json(box).get("serving") == "m4-8b"


def test_an_unfinished_apply_in_another_mode_counts_as_a_switch(box: Box) -> None:
    """The marker names the mode an unfinished apply may have brought the services up in."""
    ok(box)
    marker = {
        "release": SHA_A,
        "only": None,
        "started_at": "2026-12-01T00:00:00+00:00",
        "pod_ca_pending": [],
        "serving": "m4-8b",
    }
    (box.var_lib / "apply-in-progress.json").write_text(json.dumps(marker))
    set_live_pods(box, [["qwen3-8b", "pod-left", "ready"]])
    proc = refused(box)  # back to the recorded m3
    assert "pod-left" in proc.stderr, ran(proc)


def test_only_cannot_switch_the_mode(box: Box) -> None:
    ok(box)
    proc = refused(box, "--serving", "m4-8b", "--only", "web")
    assert "full apply" in proc.stderr, ran(proc)
    ok(box, "--serving", "m3", "--only", "web")


def test_only_is_refused_when_a_new_release_changes_the_serving_file(box: Box) -> None:
    """/run/loom/serving is mounted as a directory: rewriting it under --only web would show
    the running gateway and manager a new file with their old variables."""
    ok(box)
    before = {p.name: p.read_bytes() for p in serving_dir(box).iterdir()}
    changed = m4_template("m3") + "# release B\n"
    publish_m4(box, SHA_B, files_over={"serving.m3.yaml": changed.encode()})
    proc = refused(box, "--only", "web", sha=SHA_B)
    assert "include gateway and poolmgr" in proc.stderr, ran(proc)
    assert {p.name: p.read_bytes() for p in serving_dir(box).iterdir()} == before
    proc = box.deploy("apply", "--release", SHA_B, "--only", "gateway,poolmgr")
    assert proc.returncode == 0, ran(proc)
    assert (serving_dir(box) / "serving.yaml").read_text() == changed


def test_a_release_recorded_before_m4_is_in_m3(box: Box) -> None:
    """The Stage B box, deployed before M4: release.json has no `serving`. It is m3: a
    switch reads serving_pods, status says so, and acceptance runs."""
    ok(box)
    rec = release_json(box)
    del rec["serving"]
    (box.var_lib / "release.json").write_text(json.dumps(rec))
    set_live_pods(box, [["qwen3-8b", "pod-m3era", "ready"]])
    proc = refused(box, "--serving", "m4-8b")
    assert "pod-m3era" in proc.stderr, ran(proc)
    proc = box.deploy("status")
    assert "serving mode m3" in proc.stdout, ran(proc)
    mark = len(box.timeline())
    proc = box.deploy("acceptance", "--p4-release", SHA_B, timeout=110)
    assert "serving mode" not in proc.stderr, ran(proc)
    subs = [sub for n, _, sub, _ in compose_calls(box.timeline()) if n >= mark]
    assert "run" in subs, ran(proc)


def test_rollback_keeps_the_mode(box: Box) -> None:
    ok(box, "--serving", "m4-8b")
    publish_m4(box, SHA_B)
    proc = box.deploy("apply", "--release", SHA_B)
    assert proc.returncode == 0, ran(proc)
    proc = box.deploy("rollback")
    assert proc.returncode == 0, ran(proc)
    rec = release_json(box)
    assert rec["release"] == SHA_A and rec.get("serving") == "m4-8b", rec


def test_status_prints_the_mode(box: Box) -> None:
    ok(box, "--serving", "m4-70b")
    proc = box.deploy("status")
    assert "serving mode m4-70b" in proc.stdout, ran(proc)


def test_acceptance_is_refused_outside_m3(box: Box) -> None:
    """loom-m3-acceptance calls both models: in an m4 mode it would wake a paid pod."""
    ok(box, "--serving", "m4-8b")
    mark = len(box.timeline())
    proc = box.deploy("acceptance", "--p4-release", SHA_B)
    assert proc.returncode == 2 and "m4-8b" in proc.stderr, ran(proc)
    assert not [sub for n, _, sub, _ in compose_calls(box.timeline()) if n >= mark]
