"""`loom-deploy secrets init` makes the manager's SSH key, `poolmgr-ssh` (docs/phase1-m4-spec.md
§2 P7), against the kit's fake `aws` and the real openssl.

- The key is ed25519, stored as `{"private_key": <OpenSSH private key, unencrypted>,
  "public_key": "ssh-ed25519 <base64> loom-poolmgr"}`; the private key's public half is
  the public line's (checked with `cryptography`, and with `ssh-keygen -y` when it is on
  PATH, as OpenSSH reads it).
- It is made once: a second init, or one finding a value, leaves it as it is (a running pod
  authorizes the key it was created with; adoption after a restart needs the same key).
- A box whose Terraform has no `poolmgr-ssh` container yet (M3's) still inits: the key is
  skipped with a note.
- Neither half is on a command line or in the output.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from devstack_m3_kit import Box, deploy_root_base
from devstack_m4_kit import ssh_pair

from loom_devstack import deploy

GENERATED = (
    "internal-token",
    "app-db-password",
    "auth",
    "redis",
    "pod-ca",
    "poolmgr-client",
    "grafana",
)


def m4_containers_box(*, with_ssh: bool = True) -> Box:
    """A box whose Secrets Manager has the generated containers, empty, and (`with_ssh`)
    M4's `poolmgr-ssh`."""
    names = (*GENERATED, "poolmgr-ssh") if with_ssh else GENERATED
    store: dict[str, str | None] = dict.fromkeys(names)
    return Box(deploy_root_base(), store=store)


@pytest.fixture
def box() -> Iterator[Box]:
    b = m4_containers_box()
    yield b
    b.close()


def init(box: Box) -> subprocess.CompletedProcess[str]:
    proc = box.deploy("secrets", "init")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


def stored(box: Box) -> dict[str, str]:
    value = box.load_store().get("poolmgr-ssh")
    assert value, "no poolmgr-ssh value"
    doc = json.loads(value)
    assert set(doc) == {"private_key", "public_key"}, set(doc)
    return {k: str(v) for k, v in doc.items()}


def test_init_makes_an_ed25519_openssh_key(box: Box, tmp_path: Path) -> None:
    proc = init(box)
    doc = stored(box)
    key = serialization.load_ssh_private_key(doc["private_key"].encode(), password=None)
    assert isinstance(key, ed25519.Ed25519PrivateKey)
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    words = doc["public_key"].split()
    assert words[0] == "ssh-ed25519" and words[2:] == ["loom-poolmgr"], doc["public_key"]
    assert " ".join(words[:2]).encode() == public, "the public line is not the key's"
    # Neither half leaves Secrets Manager: not on a command line, not in the output.
    lines = [ln for ln in doc["private_key"].splitlines() if len(ln) >= 40]
    for s in [*lines, words[1]]:
        assert s not in box.all_argv(), "a part of the SSH key is on a command line"
        assert s not in proc.stdout + proc.stderr, "init printed a part of the SSH key"
    keygen = shutil.which("ssh-keygen")
    if keygen:  # OpenSSH itself reads it (the manager's ssh does)
        path = tmp_path / "id_ed25519"
        path.write_text(doc["private_key"])
        path.chmod(0o600)
        r = subprocess.run([keygen, "-y", "-f", str(path)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert r.stdout.split()[:2] == words[:2]


def test_two_inits_make_two_different_keys_on_two_boxes() -> None:
    boxes = [m4_containers_box(), m4_containers_box()]
    try:
        for b in boxes:
            init(b)
        assert stored(boxes[0])["private_key"] != stored(boxes[1])["private_key"]
    finally:
        for b in boxes:
            b.close()


def test_a_second_init_keeps_the_key(box: Box) -> None:
    init(box)
    first = box.load_store()["poolmgr-ssh"]
    proc = init(box)
    assert box.load_store()["poolmgr-ssh"] == first, "a second init replaced the SSH key"
    assert "loom/platform/poolmgr-ssh already has a value" in proc.stdout


def test_init_never_replaces_a_key_that_is_there(box: Box) -> None:
    private, public = ssh_pair()
    value = json.dumps({"private_key": private, "public_key": public})
    box.store["poolmgr-ssh"] = value
    box.save_store()
    init(box)
    assert box.load_store()["poolmgr-ssh"] == value


def test_init_without_the_m4_container_skips_the_key() -> None:
    b = m4_containers_box(with_ssh=False)
    try:
        proc = b.deploy("secrets", "init")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "poolmgr-ssh does not exist" in proc.stdout, proc.stdout
        assert "poolmgr-ssh" not in b.load_store()
    finally:
        b.close()


def test_the_public_blob_reader_reads_cryptographys_keys() -> None:
    """`openssh_public_blob` (the render's check that the two halves match) reads an
    OpenSSH key another writer made, and refuses an encrypted one."""
    private, public = ssh_pair()
    assert deploy.openssh_public_blob(private) == base64.b64decode(public.split()[1])
    # The same key marked encrypted (cipher aes256-ctr): the manager has no passphrase.
    body = "".join(private.splitlines()[1:-1])
    blob = base64.b64decode(body)
    none = len(b"none").to_bytes(4, "big") + b"none"
    cipher = len(b"aes256-ctr").to_bytes(4, "big") + b"aes256-ctr"
    locked = blob.replace(none, cipher, 1)
    assert locked != blob
    text = base64.b64encode(locked).decode()
    pem = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        + "\n".join(text[i : i + 70] for i in range(0, len(text), 70))
        + "\n-----END OPENSSH PRIVATE KEY-----\n"
    )
    assert deploy.openssh_public_blob(pem) is None
    assert deploy.openssh_public_blob("not a key") is None
