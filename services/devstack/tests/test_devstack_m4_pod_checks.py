"""`m4_pod_checks`, the script `loom-m4-acceptance`'s pod items pipe into the poolmgr
container (docs/phase1-m4-spec.md §7 "Secrets"): SSH only with the pinned host key and
the script on stdin, a throwaway key that leaves nothing behind, C14's sshd summary
(the key blobs compared in the container, never printed), metric parsing, and the
program as piped (`with_data`) printing one JSON line. Offline: `subprocess.run` is faked.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from loom_devstack import m4_pod_checks as pc
from loom_devstack.m4_session import with_data

MANAGER_PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIManagerBlob loom-poolmgr"


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The poolmgr container's SSH files: the manager's key and a pod's known_hosts."""
    key = tmp_path / "secrets" / "id_ed25519"
    key.parent.mkdir()
    key.write_text("PRIVATE KEY\n")
    key.with_name("id_ed25519.pub").write_text(MANAGER_PUB + "\n")
    known = tmp_path / "state" / "known_hosts"
    known.mkdir(parents=True)
    (known / "pod1.known_hosts").write_text("[198.51.100.7]:40022 ssh-ed25519 AAAAhost\n")
    monkeypatch.setenv("LOOM_POOLMGR_SSH_KEY", str(key))
    monkeypatch.setenv("LOOM_POOLMGR_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


TARGET = {"pod_id": "pod1", "host": "198.51.100.7", "port": 40022}


class FakeRun:
    """`subprocess.run` for ssh and ssh-keygen: records argv and input."""

    def __init__(self, ssh_rc: int = 0, stdout: str = "") -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.ssh_rc = ssh_rc
        self.stdout = stdout
        self.seen_tmp: list[Path] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kw.get("input")))
        if argv[0] == "ssh-keygen":
            key = Path(argv[argv.index("-f") + 1])
            key.write_text("THROWAWAY PRIVATE\n")
            key.with_name(key.name + ".pub").write_text("ssh-ed25519 AAAAthrowaway m4\n")
            self.seen_tmp.append(key.parent)
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv[0] == "ssh"
        return subprocess.CompletedProcess(argv, self.ssh_rc, self.stdout, "Permission denied")


def option(argv: list[str], name: str) -> str:
    return next(a.split("=", 1)[1] for a in argv if a.startswith(name + "="))


def test_ssh_pins_the_host_key_and_sends_the_script_on_stdin(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = FakeRun(stdout="keys 1\n")
    monkeypatch.setattr(pc.subprocess, "run", run)
    out = pc.ssh(TARGET, "echo secret-free\n", timeout_s=30)
    assert out == {"rc": 0, "stdout": "keys 1\n", "stderr_tail": "Permission denied"}
    argv, stdin = run.calls[0]
    assert stdin == "echo secret-free\n"
    assert "echo secret-free" not in " ".join(argv)
    assert option(argv, "StrictHostKeyChecking") == "yes"
    assert Path(option(argv, "UserKnownHostsFile")) == (
        box / "state" / "known_hosts" / "pod1.known_hosts"
    )
    assert argv[argv.index("-i") + 1] == str(box / "secrets" / "id_ed25519")
    assert argv[-2:] == ["root@198.51.100.7", "bash -s"]


def test_strict_argv_never_accepts_a_new_host_key() -> None:
    assert pc.strict_argv(["ssh", "-o", "StrictHostKeyChecking=accept-new"]) == [
        "ssh",
        "-o",
        "StrictHostKeyChecking=yes",
    ]
    with pytest.raises(SystemExit):
        pc.strict_argv(["ssh", "-o", "StrictHostKeyChecking=no"])


@pytest.mark.parametrize("bad", ["../etc/passwd", "a/b", "", None, "x" * 65, "-rf"])
def test_a_pod_id_is_never_a_path(bad: Any) -> None:
    with pytest.raises(SystemExit):
        pc.check_pod_id(bad)


def test_pod_sshd_compares_keys_in_the_container_and_refuses_a_throwaway_key(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pod_out = (
        "keys 1\n"
        "keyblob AAAAC3NzaC1lZDI1NTE5AAAAIManagerBlob\n"
        "cfg PermitRootLogin prohibit-password\n"
        "cfg AllowUsers root\n"
        "cfg PasswordAuthentication no\n"
        "cfg PasswordAuthentication yes\n"  # sshd takes the first value
        "sshd_procs 1\n"
    )

    class Run(FakeRun):
        def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "ssh" and "THROWAWAY" not in self._key(argv):
                self.calls.append((list(argv), kw.get("input")))
                return subprocess.CompletedProcess(argv, 0, pod_out, "")
            return super().__call__(argv, **kw)

        @staticmethod
        def _key(argv: list[str]) -> str:
            return Path(argv[argv.index("-i") + 1]).read_text()

    run = Run(ssh_rc=255)
    monkeypatch.setattr(pc.subprocess, "run", run)
    out = pc.pod_sshd(TARGET)
    assert out["authorized_keys"] == 1
    assert out["manager_key"] is True
    assert out["other_keys"] == 0
    assert out["config"] == {
        "PermitRootLogin": "prohibit-password",
        "AllowUsers": "root",
        "PasswordAuthentication": "no",
    }
    assert out["throwaway_rc"] == 255
    assert "keyblob" not in json.dumps(out) and "ManagerBlob" not in json.dumps(out)
    # The throwaway login used a copy of the pinned known_hosts, strictly, and its
    # directory (key and copy) is gone.
    ssh_calls = [a for a, _ in run.calls if a[0] == "ssh"]
    tw = ssh_calls[-1]
    assert option(tw, "StrictHostKeyChecking") == "yes"
    assert Path(option(tw, "UserKnownHostsFile")).parent == run.seen_tmp[0]
    assert not run.seen_tmp[0].exists()
    assert (box / "state" / "known_hosts" / "pod1.known_hosts").read_text().startswith("[198")


def test_sshd_summary_counts_other_keys() -> None:
    out = pc.sshd_summary(
        "keys 2\nkeyblob AAAAother\nkeyblob AAAAmine\n", pc.key_blob("ssh-ed25519 AAAAmine c")
    )
    assert out["authorized_keys"] == 2
    assert out["manager_key"] is True
    assert out["other_keys"] == 1
    assert pc.sshd_summary("keys missing\n", "AAAAmine")["authorized_keys"] is None


def test_metric_names_and_samples() -> None:
    text = (
        "# HELP vllm:prompt_tokens Prompt tokens\n"
        "# TYPE vllm:prompt_tokens counter\n"
        'vllm:prompt_tokens_total{model_name="m"} 12.0\n'
        'vllm:time_to_first_token_seconds_bucket{le="0.1"} 3\n'
        'loom_poolmgr_lease_renewals_total{result="ok"} 4.0\n'
        'loom_poolmgr_lease_renewals_total{result="error"} 0.0\n'
    )
    assert pc.metric_names(text) == [
        "loom_poolmgr_lease_renewals_total",
        "vllm:prompt_tokens",
        "vllm:prompt_tokens_total",
        "vllm:time_to_first_token_seconds_bucket",
    ]
    assert pc.samples(text, ["loom_poolmgr_lease_renewals_total"]) == [
        ["loom_poolmgr_lease_renewals_total", {"result": "ok"}, 4.0],
        ["loom_poolmgr_lease_renewals_total", {"result": "error"}, 0.0],
    ]


def test_gpu_runtime_without_a_key_is_not_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    assert pc.gpu_runtime({"pod_id": "pod1"}) == {
        "available": False,
        "error": "RUNPOD_API_KEY is not set",
    }


def test_main_dispatches_with_m4_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pc, "M4_DATA", {"pod_id": "pod1"}, raising=False)
    monkeypatch.setattr(pc, "lease_record", lambda d: {"available": True, "pod": d["pod_id"]})
    buf = io.StringIO()
    with redirect_stdout(buf):
        pc.main(["lease-record"])
    assert json.loads(buf.getvalue()) == {"available": True, "pod": "pod1"}
    with pytest.raises(SystemExit):
        pc.main(["no-such-command"])


def test_the_piped_program_prints_one_json_line(tmp_path: Path) -> None:
    """As `PoolmgrExec.module` runs it: `python -` with the program (and M4_DATA) on
    stdin. Without the lease writer's settings the prefix is not available."""
    source = (Path(pc.__file__)).read_text()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "AWS_"))}
    r = subprocess.run(
        [sys.executable, "-", "lease-prefix"],
        input=with_data(source, None),
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines() == ['{"available": false}']


# ---------------------------------------------------------------------------- lease records

ACCOUNT = "123456789012"
DENIED = (
    "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: User:"
    f" arn:aws:iam::{ACCOUNT}:user/loom-poolmgr-lease-writer is not authorized to perform:"
    f" s3:ListBucket on resource: arn:aws:s3:::loom-platform-leases-{ACCOUNT}"
)


class Denied(Exception):
    """botocore's ClientError as far as the script reads it: `response` and a message
    naming the writer's ARN and the bucket."""

    def __init__(self, code: str = "AccessDenied") -> None:
        super().__init__(DENIED)
        self.response = {"Error": {"Code": code, "Message": DENIED}}


class LeaseS3:
    """An S3 client whose GetObject of a missing key answers 403 (the writer's
    ListBucket is conditional on `s3:prefix`, so S3 may not say 404)."""

    def __init__(self, objects: dict[str, bytes], fail: dict[str, Exception] | None = None):
        self.objects = objects
        self.fail = fail or {}
        self.calls: list[tuple[str, str]] = []

    def list_objects_v2(self, Bucket: str, Prefix: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("list", Prefix))
        if "list" in self.fail:
            raise self.fail["list"]
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": False}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append(("get", Key))
        if "get" in self.fail:
            raise self.fail["get"]
        if Key not in self.objects:
            raise Denied()
        body = self.objects[Key]
        return {"Body": io.BytesIO(body), "LastModified": None}


@pytest.fixture
def lease_s3(monkeypatch: pytest.MonkeyPatch) -> Callable[..., LeaseS3]:
    monkeypatch.setenv("LOOM_POOLMGR_LEASE_BUCKET", f"loom-platform-leases-{ACCOUNT}")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/run/loom/secrets/poolmgr/aws-credentials")

    def make(objects: dict[str, bytes], fail: dict[str, Exception] | None = None) -> LeaseS3:
        client = LeaseS3(objects, fail)
        boto3 = SimpleNamespace(client=lambda name: client)
        monkeypatch.setattr(pc.importlib, "import_module", lambda name: boto3)
        return client

    return make


def test_lease_record_tells_missing_from_refused(lease_s3: Callable[..., LeaseS3]) -> None:
    """Existence comes from a list of the exact key, so a missing record is `exists:
    false` even where a GetObject of it would answer 403."""
    rec = json.dumps({"lease_until": "2026-12-07T12:20:00+00:00", "written_at": "x"}).encode()
    s3 = lease_s3({"serving/leases/pod1": rec})
    got = pc.lease_record({"pod_id": "pod1"})
    assert got["exists"] is True and got["lease_until"] == "2026-12-07T12:20:00+00:00"
    assert pc.lease_record({"pod_id": "pod2"}) == {"available": True, "exists": False}
    assert ("get", "serving/leases/pod2") not in s3.calls  # never a get of a missing key


@pytest.mark.parametrize("cmd", ["lease-record", "lease-prefix"])
def test_a_failed_lease_call_prints_its_code_never_the_account_id(
    lease_s3: Callable[..., LeaseS3], monkeypatch: pytest.MonkeyPatch, cmd: str
) -> None:
    lease_s3({}, fail={"list": Denied()})
    monkeypatch.setattr(pc, "M4_DATA", {"pod_id": "pod1"}, raising=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        pc.main([cmd])
    out = buf.getvalue()
    assert json.loads(out) == {"available": True, "error": "AccessDenied"}
    assert ACCOUNT not in out
    lease_s3({}, fail={"list": OSError(f"connect to loom-platform-leases-{ACCOUNT}.s3")})
    buf = io.StringIO()
    with redirect_stdout(buf):
        pc.main([cmd])
    assert json.loads(buf.getvalue()) == {"available": True, "error": "OSError"}


def test_the_clock_offset_is_the_tightest_rounds_interval() -> None:
    """C15 (§9 Q11): theta = pod - box lies in [p - t2, p - t1]; the round with the
    smallest t2 - t1 bounds it."""
    rounds = [(100.0, 100.5, 102.2), (110.0, 110.02, 112.01), (120.0, 120.1, 122.05)]
    got = pc.clock_offset(rounds)
    assert got["measured"] is True and got["rounds"] == 3
    assert got["theta_lo"] == pytest.approx(1.99) and got["theta_hi"] == pytest.approx(2.01)
    assert got["rtt_ms"] == pytest.approx(20.0)
    assert pc.clock_offset([]) == {"measured": False, "rounds": 0}


def _clock_on_a_local_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> dict[str, Any]:
    """`pod_clock` with the SSH command replaced by a local shell (the same pipe, the same
    script on stdin, the same loop reading lines and select on its stdout)."""
    monkeypatch.setenv("LOOM_POOLMGR_SSH_KEY", str(tmp_path / "id_ed25519"))
    monkeypatch.setenv("LOOM_POOLMGR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(pc, "strict_argv", lambda _argv: list(argv))
    return pc.pod_clock({"pod_id": "pod1", "host": "198.51.100.7", "port": 40022})


@pytest.mark.skipif(sys.platform == "win32", reason="select on a pipe is POSIX only")
def test_pod_clock_measures_a_shell_on_the_same_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """C15 (§9 Q11): a shell on this machine's clock reads theta near 0, every round."""
    got = _clock_on_a_local_shell(monkeypatch, tmp_path, ["bash", "-s"])
    assert got["measured"] is True and got["rounds"] == pc.CLOCK_ROUNDS, got
    assert got["theta_lo"] <= got["theta_hi"]
    assert got["theta_lo"] <= 0.001 and got["theta_hi"] >= -0.001  # 0 inside, to %N's rounding
    assert got["rtt_ms"] >= 0.0


@pytest.mark.skipif(sys.platform == "win32", reason="select on a pipe is POSIX only")
def test_pod_clock_is_unmeasured_when_a_line_is_not_a_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A login banner (or any other text) before the answers: never read as a time."""
    got = _clock_on_a_local_shell(
        monkeypatch, tmp_path, ["bash", "-c", "echo 'Welcome to the pod'; exec bash -s"]
    )
    assert got["measured"] is False and got["error"] == "ValueError", got


@pytest.mark.skipif(sys.platform == "win32", reason="select on a pipe is POSIX only")
def test_pod_clock_is_unmeasured_when_the_session_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    got = _clock_on_a_local_shell(monkeypatch, tmp_path, ["true"])
    assert got["measured"] is False and got["error"] in ("EOFError", "BrokenPipeError"), got


# ---------------------------------------------------------------------------- pod-logs


def fetch_output(engine: bytes, big: int = 0) -> str:
    """`loom_poolmgr.podlogs.FETCH_SCRIPT`'s stdout for an engine log (and `big` bytes of
    sampler lines, to show the whole output is read here, past `STDOUT_MAX`)."""
    import base64
    import gzip

    def block(kind: str, path: str, data: bytes) -> str:
        payload = base64.b64encode(gzip.compress(data, compresslevel=0)).decode()
        return f"loom-log {kind} {path} {len(data)}\n{payload}\n"

    out = block("engine", "/var/log/loom/engine.log", engine)
    if big:
        line = b'{"kind":"s","t":1}\n'
        stats = line * (big // len(line) + 1)
        out += block("podstats", "/var/log/loom/podstats/podstats.jsonl", stats)
    return out + "loom-log-end\n"


def test_pod_logs_archives_the_pods_files_and_prints_only_names_and_hashes(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M4 D2: the fetch's whole output (here over `STDOUT_MAX`) is read in the container
    and archived with the manager's own writer; only names, sizes and sha256 leave."""
    import hashlib

    from loom_poolmgr import podlogs

    run = FakeRun(stdout=fetch_output(b"INFO engine up\n", big=pc.STDOUT_MAX + 1000))
    monkeypatch.setattr(pc.subprocess, "run", run)
    out = pc.pod_logs({**TARGET, "label": "c9", "timeout_s": 30})
    argv, stdin = run.calls[0]
    assert stdin == podlogs.FETCH_SCRIPT
    assert option(argv, "StrictHostKeyChecking") == "yes"
    assert out["rc"] == 0 and out["problems"] == []
    names = sorted(f["name"] for f in out["files"])
    assert [n.split("Z-", 1)[1] for n in names] == [
        "pod1-m4-c9-engine.log",
        "pod1-m4-c9-podstats.jsonl",
    ]
    archive = box / "state" / "pod-logs"
    for f in out["files"]:
        body = (archive / f["name"]).read_bytes()
        assert f["bytes"] == len(body) and f["sha256"] == hashlib.sha256(body).hexdigest()
    engine = (archive / names[0]).read_text().splitlines()
    assert engine[0] == "INFO engine up" and "the M4 driver's copy at c9" in engine[-1]
    assert "INFO engine up" not in json.dumps(out)  # no log text leaves the container


def test_pod_logs_reports_a_failed_ssh_and_refuses_a_bad_label(
    box: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pc.subprocess, "run", FakeRun(ssh_rc=255))
    out = pc.pod_logs({**TARGET, "label": "c12"})
    assert out == {"rc": 255, "files": [], "problems": [], "stderr_tail": "Permission denied"}
    assert not (box / "state" / "pod-logs").exists()
    with pytest.raises(SystemExit, match="bad label"):
        pc.pod_logs({**TARGET, "label": "../c12"})
