"""M4-1 T7: `loom-deploy apply` through a pod CA rollover (docs/m4-1-ca-rollover-spec.md,
"Rollover sequence", "Secret operations", "loom-deploy rules").

`loom-deploy` runs as on the box against the fakes of `devstack_m3_kit.Box` (fake `aws`
with a Secrets Manager, fake `docker` and `chown`, the real `openssl`). The secrets are
real certificates: two pod CAs A and B, each with a manager client certificate
(`devstack_m3_kit.make_pod_ca`). The steps put the secrets as the runbook does:

    0 normal    pod-ca A, poolmgr-client A, pod-ca-next absent
    1 add       pod-ca-next = B's crt
    2 switch    pod-ca-next = A's crt, pod-ca B, poolmgr-client B
    3 drop      pod-ca-next = {}
    rollback 2->1: pod-ca A, poolmgr-client A, pod-ca-next B; rollback 1->0: pod-ca-next {}

What is checked:
- rendering: the gateway's `pod-ca.crt` and the manager's new `ca-bundle.crt` hold the
  bundle (pod-ca plus pod-ca-next, each once, sorted by sha256 of the DER); the manager's
  `ca.crt` stays the signer; `deploy/compose.prod.yml` gives the manager
  `LOOM_POOLMGR_CA_BUNDLE`;
- recreates: the gateway is never `--force-recreate`d by a CA change (it hot-reloads the
  bundle), but still is for a changed `redis-ca.crt`; the manager is, at each CA step,
  and also on a retry whose render matches an earlier failed apply's (failed at pull,
  migrate or Redis, a forced switch included), but not by an apply with no CA change; the
  fake docker restarts a service only on its first `up` or `--force-recreate` (as
  compose does for bind-mounted files) and records the files it loaded, which must match
  the render after each successful step;
- the record: `release.json`'s `pod_ca` (`signer`, `bundle`, `client`: sha256 of each
  certificate's DER) is written only by a successful apply that brought the poolmgr up;
- the guards: steps 1-3 and both rollbacks pass; the skips 0->2 and 1->3 and a step 2 with
  `pod-ca-next` left empty are refused; a step-1 apply that failed after render leaves the
  record, so a following step 2 is refused; a step-2 apply that brought the manager up and
  then failed can be retried or rolled back to step 1, but step 0 is refused (the marker's
  `pod_ca_pending`), also after a rollback that failed before the manager's update; a
  step-2 apply that failed at pull (no marker, but Docker may restart the manager on the
  rendered files) can be retried or rolled back to step 1, but step 0 is refused, also
  after a rollback that then failed before the manager's update; the
  switch is refused while the gateway's `pod-ca.crt` lacks the new signer or is younger
  than 2 x `LOOM_GATEWAY_CERT_CHECK_S` (120 s), and passes with no gateway file (a reboot
  emptied /run/loom); the drop is refused while the gateway's `loom-gateway.pem` is not
  from a CA in the new bundle or is younger than 120 s; an `--only` without the poolmgr is
  refused when the poolmgr's CA material changed; on a box upgraded from M3 (no `pod_ca`
  record) the rendered poolmgr `ca.crt` stands for the signer and the bundle;
- the gateway's `pod-ca.crt` (hot-reloaded) is owned by the gateway's uid before it is
  renamed into place, and an apply that renders the same bundle leaves the file (and its
  mtime, the switch guard's clock) as it is;
- refusals (exit 2) on CA and pairing problems: a certificate without BasicConstraints
  CA:TRUE, a `pod-ca` key that is not the certificate's, a `poolmgr-client` not signed by
  `pod-ca` or with another key, a switch to a signer with 2 days or less left (the
  manager's `server_cert_renew_before_s`); an expired CA in `pod-ca-next` is a warning;
  `--force-ca-switch` lifts the switch and drop guards only;
- a refusal changes nothing (no file under the deploy root, no `up`), and `pod-ca-next`'s
  value is on no command line, in no output, log or temporary file;
- every apply prints the bundle, one line per CA (common name, sha256 prefix, `signer`
  marked), the manager's `State.StartedAt`, and "CA rollover in progress" while the
  bundle holds more than the signer; `loom-deploy status` prints the recorded `pod_ca`.

Most tests start from a state (`STATES`) built once per session and copied (`at`,
`Box.clone`): the flake check runs every test 20 times under CPU load.

Linux only (a tmpfs deploy root under /dev/shm, POSIX modes, openssl).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import ssl
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from devstack_m3_kit import (
    PROD,
    Box,
    PodCa,
    chowns,
    compose_calls,
    deploy_root_base,
    make_pod_ca,
    site,
    text_files,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the box is Linux")

SHA = "c3" * 20
MIN_AGE_S = 120  # 2 x LOOM_GATEWAY_CERT_CHECK_S (60 s): the switch and drop guards' minimum age
OLD_S = 600  # a gateway file written this long ago is old enough for the switch or the drop
GATEWAY_UID = 10001  # the gateway image's user (deploy.UIDS)


@pytest.fixture(scope="session")
def ab() -> tuple[PodCa, PodCa]:
    return make_pod_ca("Loom pod CA A-m41"), make_pod_ca("Loom pod CA B-m41")


@pytest.fixture
def box(ab: tuple[PodCa, PodCa]) -> Iterator[Box]:
    a, _ = ab
    b = Box(deploy_root_base(), site_doc=site())
    b.store["pod-ca"] = a.pod_ca_secret()
    b.store["poolmgr-client"] = a.client_secret()
    b.store.pop("pod-ca-next", None)  # no AWSCURRENT version (a new container)
    b.save_store()
    b.publish(SHA)
    try:
        yield b
    finally:
        b.close()


At = Callable[[str], Box]
# The states a test can start from (`at`): each is built once per session (per xdist
# worker; session-scoped, so xdist and pytest-repeat moving between modules do not
# rebuild it) from the one before it, and every test gets its own copy (`Box.clone`, which
# keeps the files' ages relative to now). Building runs the same applies and checks the
# tests used to run themselves; `test_steps_0_to_3` still walks 0 to 3 from scratch.
STATES = {
    "0": None,  # step 0 applied
    "1": "0",  # step 1 applied
    "2": "1",  # step 2 applied (the gateway had loaded {A,B} first)
    "failed-2": "1",  # `fail_step_2`
    "failed-2-pull": "1",  # `fail_step_2_at_pull`
}


def _prepare(state: str, box: Box, a: PodCa, b: PodCa) -> None:
    """Take `box`, at the state before `state` (`STATES`), to `state`."""
    if state == "0":
        ok(box)
    elif state == "1":
        put(box, nxt=b.next_secret())
        ok(box)
    elif state == "2":
        age_gateway_bundle(box, OLD_S)  # the gateway has loaded {A,B}
        put(box, nxt=a.next_secret(), pod_ca=b, client=b)
        ok(box)
    elif state == "failed-2":
        fail_step_2(box, a, b)
    elif state == "failed-2-pull":
        fail_step_2_at_pull(box, a, b)
    else:
        raise AssertionError(state)


@pytest.fixture(scope="session")
def templates() -> Iterator[dict[str, Box]]:
    made: dict[str, Box] = {}
    try:
        yield made
    finally:
        for t in made.values():
            t.close()


@pytest.fixture
def at(box: Box, templates: dict[str, Box], ab: tuple[PodCa, PodCa]) -> Iterator[At]:
    """`at(state)`: a box of its own at `state` (`STATES`). `box` (fresh, with step 0's
    secrets) is the root of the templates the first time this module needs one."""
    clones: list[Box] = []

    def template(state: str) -> Box:
        if state not in templates:
            before = STATES[state]
            t = box.clone() if before is None else template(before).clone()
            _prepare(state, t, *ab)
            templates[state] = t
        return templates[state]

    def get(state: str) -> Box:
        c = template(state).clone()
        clones.append(c)
        return c

    try:
        yield get
    finally:
        for c in clones:
            c.close()


# ---------------------------------------------------------------- helpers


def ran(proc: Any) -> str:
    out, err = proc.stdout[-3000:], proc.stderr[-3000:]
    return f"exit {proc.returncode}\n--- stdout\n{out}\n--- stderr\n{err}"


def put(
    box: Box,
    *,
    pod_ca: PodCa | None = None,
    client: PodCa | None = None,
    nxt: str | bool | None = False,
) -> None:
    """Put secrets as the runbook does; `nxt=None` removes `pod-ca-next`'s value,
    `False` leaves it."""
    if pod_ca is not None:
        box.store["pod-ca"] = pod_ca.pod_ca_secret()
    if client is not None:
        box.store["poolmgr-client"] = client.client_secret()
    if nxt is None:
        box.store.pop("pod-ca-next", None)
    elif nxt is not False:
        box.store["pod-ca-next"] = str(nxt)
    box.save_store()


def apply(box: Box, *extra: str) -> Any:
    """`loom-deploy apply` ran (no import error, its options were accepted: argparse's
    usage error also exits 2)."""
    proc = box.deploy("apply", "--release", SHA, *extra)
    assert "No module named" not in proc.stderr, ran(proc)
    assert "unrecognized arguments" not in proc.stderr, ran(proc)
    return proc


def ok(box: Box, *extra: str) -> Any:
    proc = apply(box, *extra)
    assert proc.returncode == 0, ran(proc)
    return proc


def secret_file(box: Box, svc: str, name: str) -> Path:
    return box.run_loom / "secrets" / svc / name


def ders(path: Path) -> list[bytes]:
    text = path.read_text()
    out, begin, end = [], "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
    while begin in text:
        start = text.index(begin)
        stop = text.index(end, start) + len(end)
        out.append(ssl.PEM_cert_to_DER_cert(text[start:stop]))
        text = text[stop:]
    return out


def sha(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def expected(*cas: PodCa) -> list[bytes]:
    return sorted({c.der for c in cas}, key=sha)


def assert_rendered(box: Box, signer: PodCa, *bundle: PodCa) -> None:
    want = expected(*bundle)
    assert ders(secret_file(box, "gateway", "pod-ca.crt")) == want, "gateway pod-ca.crt"
    assert ders(secret_file(box, "poolmgr", "ca-bundle.crt")) == want, "poolmgr ca-bundle.crt"
    assert ders(secret_file(box, "poolmgr", "ca.crt")) == [signer.der], "poolmgr ca.crt"


def record(box: Box) -> dict[str, Any] | None:
    rec = json.loads((box.var_lib / "release.json").read_text())
    value = rec.get("pod_ca")
    return value if isinstance(value, dict) else None


def assert_record(box: Box, signer: PodCa, *bundle: PodCa) -> None:
    rec = record(box)
    assert rec is not None, "release.json has no pod_ca"
    assert rec.get("signer") == signer.sha256, rec
    assert rec.get("client") == signer.client_sha256, rec
    got = rec.get("bundle")
    assert isinstance(got, list) and len(got) == len(set(got)), rec
    assert set(got) == {c.sha256 for c in bundle}, rec


def strip_record(box: Box) -> None:
    """release.json as an M3 loom-deploy wrote it (no pod_ca)."""
    path = box.var_lib / "release.json"
    rec = json.loads(path.read_text())
    rec.pop("pod_ca", None)
    path.write_text(json.dumps(rec, indent=2) + "\n")


def ups_since(box: Box, mark: int) -> dict[str, list[str]]:
    """Each service brought `up` after timeline index `mark`, with that call's arguments."""
    out: dict[str, list[str]] = {}
    for n, _, sub, rest in compose_calls(box.timeline()):
        if n < mark or sub != "up":
            continue
        for word in rest:
            if not word.startswith("-"):
                out[word] = rest
    return out


def forced_since(box: Box, mark: int) -> set[str]:
    return {svc for svc, rest in ups_since(box, mark).items() if "--force-recreate" in rest}


def assert_manager_loaded_render(box: Box) -> None:
    """The running manager (the fake docker's last start of poolmgr, which records the
    sha256 of each file in its secret directory) loaded the rendered CA files: the record
    describes a manager that really runs (review round 3)."""
    loaded = box.load_docker().get("loaded", {}).get("poolmgr", {})
    for name in ("ca.crt", "ca-bundle.crt", "client.crt"):
        want = hashlib.sha256(secret_file(box, "poolmgr", name).read_bytes()).hexdigest()
        assert loaded.get(name) == want, f"the running manager did not load this {name}"


def set_docker(box: Box, **values: Any) -> None:
    box.docker_cfg = box.load_docker()  # the fake docker rewrites docker.json
    box.docker_cfg.update(values)
    box.save_docker()


def gateway_pem(box: Box) -> Path:
    return box.var_lib / "gateway-cert" / "loom-gateway.pem"


def put_gateway_cert(box: Box, ca: PodCa | None, *, age_s: float) -> None:
    """The manager's `loom-gateway.pem` (from `ca`, or the one there) written `age_s` ago."""
    path = gateway_pem(box)
    if ca is not None:
        tmp = path.with_name(".m41-test.tmp")
        tmp.write_text(ca.gateway_pem())
        os.replace(tmp, path)
    t = time.time() - age_s
    os.utime(path, (t, t))


def gateway_bundle(box: Box) -> Path:
    return secret_file(box, "gateway", "pod-ca.crt")


def age_gateway_bundle(box: Box, age_s: float) -> None:
    """The gateway's rendered `pod-ca.crt` written `age_s` ago (it has had time to load it)."""
    t = time.time() - age_s
    os.utime(gateway_bundle(box), (t, t))


def snapshot(box: Box) -> dict[str, Any]:
    """Every file under the deploy root (content and mtime), for "nothing changed"; not
    the deploy log (a refusal is logged) nor the fetched release (fetched before render)."""
    out: dict[str, Any] = {}
    releases = box.var_lib / "releases"
    for p in sorted(box.root.rglob("*")):
        if p.is_relative_to(releases) or p.name == "deploy.log":
            continue
        if p.is_file() and not p.is_symlink():
            out[str(p)] = (p.read_bytes(), p.stat().st_mtime_ns)
    return out


def refused(box: Box, *extra: str) -> Any:
    """An apply that must be refused (exit 2, `refused: ...`) and change nothing."""
    before, mark = snapshot(box), len(box.timeline())
    proc = apply(box, *extra)
    assert proc.returncode == 2, ran(proc)
    assert "refused" in proc.stdout + proc.stderr, ran(proc)
    assert ups_since(box, mark) == {}, "a refused apply brought services up"
    assert snapshot(box) == before, "a refused apply changed files under the deploy root"
    return proc


# ---------------------------------------------------------------- rendering and recreates


def test_the_compose_file_gives_the_manager_its_bundle() -> None:
    doc = yaml.safe_load(PROD.read_text())
    env = doc["services"]["poolmgr"]["environment"]
    assert env.get("LOOM_POOLMGR_CA_BUNDLE") == "/run/loom/secrets/poolmgr/ca-bundle.crt", env
    assert env.get("LOOM_POOLMGR_CA_CERT") == "/run/loom/secrets/poolmgr/ca.crt", env


def test_steps_0_to_3(box: Box, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    ok(box)
    assert_rendered(box, a, a)
    assert_record(box, a, a)
    assert_manager_loaded_render(box)

    mark = len(box.timeline())
    put(box, nxt=b.next_secret())
    ok(box)
    assert_rendered(box, a, a, b)
    assert_record(box, a, a, b)
    assert "gateway" not in forced_since(box, mark), "step 1 recreated the gateway"
    assert "poolmgr" in forced_since(box, mark), "step 1 did not recreate the manager"
    assert_manager_loaded_render(box)
    step1 = secret_file(box, "gateway", "pod-ca.crt").read_bytes()

    age_gateway_bundle(box, OLD_S)  # the gateway has loaded {A,B}
    mark = len(box.timeline())
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    ok(box)
    assert_rendered(box, b, a, b)
    assert_record(box, b, a, b)
    assert secret_file(box, "gateway", "pod-ca.crt").read_bytes() == step1, (
        "the switch changed the gateway's bundle file"
    )
    assert "gateway" not in forced_since(box, mark), "step 2 recreated the gateway"
    assert "poolmgr" in forced_since(box, mark), "step 2 did not recreate the manager"
    assert_manager_loaded_render(box)

    put_gateway_cert(box, b, age_s=OLD_S)  # the new manager issued it from B
    mark = len(box.timeline())
    put(box, nxt="{}")
    ok(box)
    assert_rendered(box, b, b)
    assert_record(box, b, b)
    assert "gateway" not in forced_since(box, mark), "step 3 recreated the gateway"
    assert "poolmgr" in forced_since(box, mark), "step 3 did not recreate the manager"
    assert_manager_loaded_render(box)
    mark = len(box.timeline())
    ok(box)  # nothing changed: the manager keeps running
    assert "poolmgr" not in forced_since(box, mark), "an unchanged apply recreated the manager"


def test_a_changed_redis_ca_still_recreates_the_gateway(at: At) -> None:
    box = at("0")
    redis = json.loads(str(box.store["redis"]))
    other = make_pod_ca("Loom Redis CA m41")
    redis["ca_crt"] = other.crt
    box.store["redis"] = json.dumps(redis)
    box.save_store()
    mark = len(box.timeline())
    ok(box)
    assert "gateway" in forced_since(box, mark), "a new redis-ca.crt did not recreate the gateway"


def test_the_apply_prints_the_bundle(box: Box, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    first = ok(box)
    assert "rollover in progress" not in (first.stdout + first.stderr).lower()
    put(box, nxt=b.next_secret())
    proc = ok(box)
    out = proc.stdout + proc.stderr
    lines = out.splitlines()
    for ca in (a, b):
        assert any(ca.cn in ln and ca.sha256[:8] in ln for ln in lines), (ca.cn, out)
    assert any("signer" in ln and a.sha256[:8] in ln for ln in lines), out
    assert not any("signer" in ln and b.sha256[:8] in ln for ln in lines), out
    assert "ca rollover in progress" in out.lower(), out
    started = box.load_docker()["started"]["poolmgr"]
    assert f"2026-11-18T00:00:{started:02d}" in out, "the manager's StartedAt is not printed"


def test_status_prints_the_recorded_pod_ca(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    box = at("1")
    proc = box.deploy("status")
    assert proc.returncode == 0, ran(proc)
    out = proc.stdout + proc.stderr
    for ca in (a, b):
        assert ca.sha256[:8] in out, (ca.cn, out)


# ---------------------------------------------------------------- the record


def test_the_record_follows_only_applies_that_bring_up_the_manager(at: At) -> None:
    box = at("0")
    before = record(box)
    assert before is not None
    ok(box, "--only", "gateway")
    assert record(box) == before, "an apply without the poolmgr rewrote pod_ca"


def test_a_failed_step_1_leaves_the_record_and_step_2_is_refused(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    a, b = ab
    box = at("0")
    put(box, nxt=b.next_secret())
    box.docker_cfg["run_exit"] = {"migrate": 1}  # fails after render, before any up
    box.save_docker()
    failed = apply(box)
    assert failed.returncode == 1, ran(failed)
    assert_record(box, a, a)
    box.docker_cfg["run_exit"] = {}
    box.save_docker()
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    proc = refused(box)
    assert "do not trust yet" in proc.stdout + proc.stderr, ran(proc)


def set_health(box: Box, health: dict[str, str]) -> None:
    box.docker_cfg = box.load_docker()  # the fake docker rewrites docker.json
    box.docker_cfg["health"] = health
    box.save_docker()


def fail_after(box: Box, svc: str) -> None:
    """A full apply whose update of `svc` times out (exit 1): ORDER brings up every
    service before it (the poolmgr before web; with a pending marker Redis comes first)."""
    set_health(box, {svc: "starting"})
    proc = box.deploy("apply", "--release", SHA, LOOM_DEPLOY_HEALTH_TIMEOUT_S="1")
    set_health(box, {})
    assert proc.returncode == 1, ran(proc)


def fail_step_2(box: Box, a: PodCa, b: PodCa) -> None:
    """From step 1: a step-2 apply recreates the manager (signer B) and then fails (web's
    update times out): the record stays at step 1, the manager runs step 2."""
    age_gateway_bundle(box, OLD_S)
    put_gateway_cert(box, a, age_s=OLD_S)  # the step-2 manager has not rewritten it yet
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    mark = len(box.timeline())
    fail_after(box, "web")
    assert "poolmgr" in ups_since(box, mark), "the failed step 2 did not bring the manager up"
    assert_record(box, a, a, b)


def test_a_failed_step_2_then_a_revert_to_step_0_is_refused(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """The record says step 1, but the manager may sign with B: dropping B is refused."""
    a, _b = ab
    box = at("failed-2")
    put(box, pod_ca=a, client=a, nxt="{}")
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)


def test_a_failed_step_2_can_be_retried_or_rolled_back(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    box = at("failed-2")
    ok(box)  # the retry
    assert_record(box, b, a, b)
    assert_manager_loaded_render(box)
    put_gateway_cert(box, b, age_s=OLD_S)
    put(box, pod_ca=a, client=a, nxt=b.next_secret())  # rollback 2->1
    ok(box)
    assert_record(box, a, a, b)


def test_the_managers_that_may_run_add_up_over_failed_applies(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """A failed step 2, then a rollback to step 1 that fails before the manager is
    recreated (Redis first): the manager still signs with B, so step 0 stays refused."""
    a, b = ab
    box = at("failed-2")
    put(box, pod_ca=a, client=a, nxt=b.next_secret())  # rollback 2->1
    mark = len(box.timeline())
    fail_after(box, "redis")
    assert "poolmgr" not in ups_since(box, mark), "the failed rollback brought the manager up"
    put(box, nxt="{}")
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)
    put(box, nxt=b.next_secret())
    mark = len(box.timeline())
    ok(box)  # the rollback, finished: its render is the failed one's, unchanged on disk
    assert "poolmgr" in forced_since(box, mark), "the finished rollback left the B manager"
    assert_record(box, a, a, b)
    assert_manager_loaded_render(box)
    put(box, nxt="{}")
    ok(box)  # then step 0
    assert_record(box, a, a)


@pytest.mark.parametrize("fails_at", ["pull", "migrate", "redis"])
def test_a_retried_step_1_recreates_the_manager(
    at: At, ab: tuple[PodCa, PodCa], fails_at: str
) -> None:
    """A step-1 apply that rendered and then failed before the manager's update leaves the
    poolmgr directory as the retry renders it; the retry must still recreate the manager
    (compose keeps a container whose bind-mounted files changed), or the record claims CA
    material the manager never loaded."""
    a, b = ab
    box = at("0")
    put(box, nxt=b.next_secret())
    if fails_at == "redis":
        fail_after(box, "redis")
    else:
        set_docker(
            box, **({"pull_exit": 1} if fails_at == "pull" else {"run_exit": {"migrate": 1}})
        )
        failed = apply(box)
        assert failed.returncode == 1, ran(failed)
        set_docker(box, pull_exit=0, run_exit={})
    assert_record(box, a, a)
    mark = len(box.timeline())
    ok(box)  # the retry
    assert "poolmgr" in forced_since(box, mark), "the retry did not recreate the manager"
    assert_rendered(box, a, a, b)
    assert_record(box, a, a, b)
    assert_manager_loaded_render(box)


def test_a_forced_switch_retried_after_a_failed_pull_recreates_the_manager(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """Compromised key: `--force-ca-switch` straight to {B}. The first apply rendered {B}
    (the gateway hot-reloads it) and failed at pull; the retry must bring up a manager
    that signs with B, or every request fails until someone restarts it."""
    _, b = ab
    box = at("0")
    put(box, pod_ca=b, client=b, nxt="{}")
    set_docker(box, pull_exit=1)
    failed = apply(box, "--force-ca-switch")
    assert failed.returncode == 1, ran(failed)
    set_docker(box, pull_exit=0)
    mark = len(box.timeline())
    ok(box, "--force-ca-switch")
    assert "poolmgr" in forced_since(box, mark), "the retry did not recreate the manager"
    assert_rendered(box, b, b)
    assert_record(box, b, b)
    assert_manager_loaded_render(box)


def fail_step_2_at_pull(box: Box, a: PodCa, b: PodCa) -> None:
    """From step 1: a step-2 apply renders (B, {A,B}) and fails at pull, before any marker:
    the record stays at step 1, but Docker restarts the manager (`restart: unless-stopped`:
    a crash, an OOM kill) on the rendered files, so it may sign with B."""
    age_gateway_bundle(box, OLD_S)
    put_gateway_cert(box, a, age_s=OLD_S)  # no manager has issued from B yet
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    set_docker(box, pull_exit=1)
    failed = apply(box)
    assert failed.returncode == 1, ran(failed)
    set_docker(box, pull_exit=0)
    assert_record(box, a, a, b)
    assert_rendered(box, b, a, b)
    assert not (box.var_lib / "apply-in-progress.json").exists(), "a failed pull left a marker"


def test_a_step_2_failed_at_pull_then_a_revert_to_step_0_is_refused(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """The rendered poolmgr files are what a restarted manager loads: dropping B is refused
    though neither the record nor a marker names B."""
    a, _b = ab
    box = at("failed-2-pull")
    put(box, pod_ca=a, client=a, nxt="{}")
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)


@pytest.mark.parametrize("then", ["retry", "rollback"])
def test_a_step_2_failed_at_pull_can_be_retried_or_rolled_back(
    at: At, ab: tuple[PodCa, PodCa], then: str
) -> None:
    a, b = ab
    box = at("failed-2-pull")
    if then == "rollback":
        put(box, pod_ca=a, client=a, nxt=b.next_secret())  # rollback 2->1
    mark = len(box.timeline())
    ok(box)
    assert "poolmgr" in forced_since(box, mark), "the apply did not recreate the manager"
    if then == "retry":
        assert_record(box, b, a, b)
    else:
        assert_record(box, a, a, b)
    assert_manager_loaded_render(box)


def test_a_rendered_signer_is_kept_in_the_marker(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """A step 2 failed at pull, then a rollback to step 1 that fails before the manager's
    update (Redis first) overwrites the rendered files with A: the manager may still sign
    with B, so the marker must keep it and step 0 stays refused."""
    a, b = ab
    box = at("failed-2-pull")
    put(box, pod_ca=a, client=a, nxt=b.next_secret())  # rollback 2->1
    mark = len(box.timeline())
    fail_after(box, "redis")
    assert "poolmgr" not in ups_since(box, mark), "the failed rollback brought the manager up"
    put(box, nxt="{}")
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)


# ---------------------------------------------------------------- the guards


def test_the_rollbacks_pass(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    box = at("2")
    put(box, pod_ca=a, client=a, nxt=b.next_secret())  # rollback 2->1
    ok(box)
    assert_rendered(box, a, a, b)
    assert_record(box, a, a, b)
    put_gateway_cert(box, a, age_s=OLD_S)  # the rolled-back manager issued it from A
    put(box, nxt="{}")  # rollback 1->0
    ok(box)
    assert_rendered(box, a, a)
    assert_record(box, a, a)


def test_the_skip_from_0_to_2_is_refused(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    box = at("0")
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    proc = refused(box)
    assert "do not trust yet" in proc.stdout + proc.stderr, ran(proc)


def test_the_skip_from_1_to_3_is_refused(at: At, ab: tuple[PodCa, PodCa]) -> None:
    _a, b = ab
    box = at("1")
    put_gateway_cert(box, None, age_s=OLD_S)
    age_gateway_bundle(box, OLD_S)  # not the switch's wait for the gateway
    put(box, nxt="{}", pod_ca=b, client=b)
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)


@pytest.mark.parametrize("empty", ["absent", "{}"])
def test_a_switch_with_pod_ca_next_empty_is_refused(
    at: At, ab: tuple[PodCa, PodCa], empty: str
) -> None:
    _a, b = ab
    box = at("1")
    put_gateway_cert(box, None, age_s=OLD_S)
    age_gateway_bundle(box, OLD_S)  # not the switch's wait for the gateway
    put(box, pod_ca=b, client=b, nxt=None if empty == "absent" else "{}")
    proc = refused(box)
    assert "drops the CA the manager signs" in proc.stdout + proc.stderr, ran(proc)


def test_the_switch_waits_for_the_gateway_to_load_the_bundle(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """Steps 1 and 2 back to back: the gateway may not have reloaded {A,B} yet."""
    a, b = ab
    box = at("1")
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    proc = refused(box)
    out = proc.stdout + proc.stderr
    assert "pod-ca.crt" in out and "may not have loaded it" in out, ran(proc)
    age_gateway_bundle(box, MIN_AGE_S + 60)
    ok(box)
    assert_record(box, b, a, b)


def test_the_switch_is_refused_while_the_gateways_bundle_lacks_the_new_ca(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    a, b = ab
    box = at("1")
    path = gateway_bundle(box)
    path.parent.chmod(0o700)
    path.chmod(0o600)
    path.write_text(a.crt)  # not this release's render: the gateway trusts A alone
    path.chmod(0o400)
    path.parent.chmod(0o500)
    age_gateway_bundle(box, OLD_S)
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    proc = refused(box)
    out = proc.stdout + proc.stderr
    assert "gateway" in out and "does not hold" in out, ran(proc)


def test_after_a_reboot_the_switch_relies_on_the_record(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """A reboot empties /run/loom (a tmpfs): no gateway file, so the gateway loads this
    render's bundle when it starts; the recorded bundle alone guards the switch."""
    a, b = ab
    box = at("1")
    for p in box.run_loom.rglob("*"):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o700)
    for p in list(box.run_loom.iterdir()):
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    ok(box)
    assert_rendered(box, b, a, b)
    assert_record(box, b, a, b)


def test_an_unchanged_bundle_file_is_left_in_place(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """Its mtime is when the gateway's trust last changed (the switch guard's clock)."""
    _a, _b = ab
    box = at("1")
    age_gateway_bundle(box, OLD_S)
    before = gateway_bundle(box).stat()
    ok(box)
    after = gateway_bundle(box).stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns), (
        "an apply with the same bundle rewrote the gateway's pod-ca.crt"
    )


def test_the_gateway_bundle_is_owned_before_it_is_placed(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """The gateway may re-read `pod-ca.crt` at any moment: it must never see the file
    owned by root (EACCES). The temp file is chowned (the test box is not root, so with
    the chown tool) before the rename."""
    _, b = ab
    box = at("0")
    put(box, nxt=b.next_secret())
    mark = len(box.timeline())
    ok(box)
    d = box.run_loom / "secrets" / "gateway"
    want = f"{GATEWAY_UID}:{GATEWAY_UID}"
    tmp = [
        (owner, rec)
        for owner, p, rec in chowns(box.timeline()[mark:])
        if p.parent == d and p.name.startswith(".pod-ca.crt") and p.name.endswith(".tmp")
    ]
    assert tmp == [(want, False)], f"the temp file was not chowned {want} first: {tmp}"


def test_the_drop_waits_for_the_gateways_new_certificate(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, b = ab
    box = at("2")
    put(box, nxt="{}")
    put_gateway_cert(box, a, age_s=OLD_S)  # the manager has not issued from B yet
    proc = refused(box)
    assert "is not issued by a CA in the new bundle" in proc.stdout + proc.stderr, ran(proc)
    put_gateway_cert(box, b, age_s=0)  # issued from B just now: the gateway may not have it
    proc = refused(box)
    out = proc.stdout + proc.stderr
    assert "loom-gateway.pem" in out and "may not have loaded it" in out, ran(proc)
    put_gateway_cert(box, None, age_s=MIN_AGE_S + 60)
    ok(box)
    assert_record(box, b, b)


def test_only_without_the_poolmgr_is_refused_when_the_ca_material_changed(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    a, b = ab
    box = at("0")
    put(box, nxt=b.next_secret())
    proc = refused(box, "--only", "gateway")
    assert "poolmgr" in proc.stdout + proc.stderr, ran(proc)
    ok(box, "--only", "gateway,poolmgr")
    assert_record(box, a, a, b)


def test_the_m3_fallback_without_a_record(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """A box upgraded from M3: the rendered poolmgr ca.crt is the signer and the bundle."""
    a, b = ab
    box = at("0")
    strip_record(box)
    put(box, nxt=a.next_secret(), pod_ca=b, client=b)
    proc = refused(box)  # 0->2 from the fallback {A}
    assert "do not trust yet" in proc.stdout + proc.stderr, ran(proc)
    put(box, pod_ca=a, client=a, nxt=b.next_secret())
    ok(box)  # step 1 from the fallback
    assert_record(box, a, a, b)


def test_force_ca_switch_lifts_the_guards(at: At, ab: tuple[PodCa, PodCa]) -> None:
    """A compromised key: straight to B with A dropped (the M3-style outage)."""
    _, b = ab
    box = at("0")
    put(box, nxt="{}", pod_ca=b, client=b)
    proc = refused(box)
    assert "do not trust yet" in proc.stdout + proc.stderr, ran(proc)
    ok(box, "--force-ca-switch")
    assert_rendered(box, b, b)
    assert_record(box, b, b)


# ---------------------------------------------------------------- CA and pairing refusals


def bad_secrets(case: str, a: PodCa, b: PodCa) -> dict[str, Any]:
    nobc = make_pod_ca("Loom pod CA no-bc-m41", basic_constraints=False)
    if case == "client-from-another-ca":
        return {"pod_ca": a, "client": b}
    if case == "pod-ca-key-not-the-certificates":
        return {"pod_ca_raw": json.dumps({"crt": a.crt, "key": b.key})}
    if case == "client-key-not-the-certificates":
        return {"client_raw": json.dumps({"crt": a.client_crt, "key": b.client_key})}
    if case == "next-without-basic-constraints":
        return {"nxt": nobc.next_secret()}
    if case == "pod-ca-without-basic-constraints":
        return {"pod_ca": nobc, "client": nobc}
    if case == "next-junk":
        return {"nxt": json.dumps({"crt": "m41-junk\n"})}
    raise AssertionError(case)


BAD = [
    "client-from-another-ca",
    "pod-ca-key-not-the-certificates",
    "client-key-not-the-certificates",
    "next-without-basic-constraints",
    "pod-ca-without-basic-constraints",
    "next-junk",
]


def put_bad(box: Box, bad: dict[str, Any]) -> None:
    put(box, pod_ca=bad.get("pod_ca"), client=bad.get("client"), nxt=bad.get("nxt", False))
    if "pod_ca_raw" in bad:
        box.store["pod-ca"] = bad["pod_ca_raw"]
    if "client_raw" in bad:
        box.store["poolmgr-client"] = bad["client_raw"]
    box.save_store()


@pytest.mark.parametrize("case", BAD)
def test_a_first_deploy_with_bad_ca_material_is_refused(
    box: Box, ab: tuple[PodCa, PodCa], case: str
) -> None:
    """No record yet (the guards pass): the CA and pairing checks alone refuse, before
    anything is rendered."""
    a, b = ab
    put_bad(box, bad_secrets(case, a, b))
    refused(box)
    assert not (box.run_loom / "secrets").exists() or not any(
        (box.run_loom / "secrets").rglob("*")
    ), "a refused first deploy rendered secrets"


@pytest.mark.parametrize("case", BAD)
def test_force_ca_switch_does_not_lift_ca_or_pairing_refusals(
    at: At, ab: tuple[PodCa, PodCa], case: str
) -> None:
    a, b = ab
    box = at("0")
    put_bad(box, bad_secrets(case, a, b))
    refused(box, "--force-ca-switch")


# ---------------------------------------------------------------- the signer's lifetime


def test_a_switch_to_a_signer_with_2_days_or_less_is_refused(
    at: At, ab: tuple[PodCa, PodCa]
) -> None:
    """The recreated manager would refuse to start (server_cert_renew_before_s, 2 days):
    refused before anything is written, `--force-ca-switch` included."""
    a, _ = ab
    short = make_pod_ca("Loom pod CA 1 day m41", days=1)
    box = at("0")
    put(box, nxt=short.next_secret())  # step 1 with the short-lived CA
    ok(box)
    age_gateway_bundle(box, OLD_S)
    put(box, nxt=a.next_secret(), pod_ca=short, client=short)
    for extra in ((), ("--force-ca-switch",)):
        proc = refused(box, *extra)
        out = proc.stdout + proc.stderr
        assert "loom/platform/pod-ca" in out and "2 days" in out, ran(proc)


def test_an_expired_ca_in_pod_ca_next_is_a_warning(at: At, ab: tuple[PodCa, PodCa]) -> None:
    a, _ = ab
    old = make_pod_ca(
        "Loom pod CA expired m41",
        days=30,
        start=dt.datetime.now(dt.UTC) - dt.timedelta(days=60),
    )
    box = at("0")
    put(box, nxt=old.next_secret())
    proc = ok(box)
    assert "expired" in (proc.stdout + proc.stderr).lower(), ran(proc)
    assert_record(box, a, a, old)


# ---------------------------------------------------------------- secrecy


def test_pod_ca_next_is_on_no_command_line_output_log_or_temporary_file(
    box: Box, ab: tuple[PodCa, PodCa]
) -> None:
    _, b = ab
    outputs = [ok(box)]
    put(box, nxt=b.next_secret())
    outputs.append(ok(box))
    # It was read and rendered (where it belongs: the services' secret files).
    assert b.der in ders(secret_file(box, "gateway", "pod-ca.crt")), "pod-ca-next not rendered"
    lines = [ln for ln in b.crt.splitlines() if len(ln) >= 40 and not ln.startswith("-----")]
    assert lines
    argv = box.all_argv()
    said = "".join(p.stdout + p.stderr for p in outputs)
    log = (box.var_lib / "deploy.log").read_text()
    left = text_files(box.tmp, box.home, box.work)
    for ln in lines:
        assert ln not in argv, "pod-ca-next's value is on a command line"
        assert ln not in said, "loom-deploy printed pod-ca-next's value"
        assert ln not in log, "the deploy log holds pod-ca-next's value"
        assert not [p for p, t in left.items() if ln in t], "pod-ca-next's value left in a file"
