"""Shared values for M4's deploy tests (docs/phase1-m4-spec.md §2 P6-P10): the M4 site
keys, the manager's M4 secrets, a release that carries a pod proxy bundle, and the live
`serving_pods` rows the fake docker's `exec` answers.

Not a test module (no `test_` prefix): imported by `test_devstack_m4_deploy_*.py`, on top
of `devstack_m3_kit.py` (its `Box`, fakes and readers).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from devstack_m3_kit import Box, deploy_files, full_store, site

# A public address (documentation ranges such as 203.0.113.0/24 are not global, and the
# deploy refuses a non-public Elastic IP).
ELASTIC_IP = "44.212.10.20"
LEASE_BUCKET = "loom-platform-leases-123456789012"
BUNDLE_PATH = "podproxy/loom-podproxy-bundle-0.1.0.tar"
M4_MODES = ("m4-8b", "m4-70b")
# The mock backend's set (serving mode m3), and the RunPod set's names (m4-*).
MOCK = {
    "LOOM_POOLMGR_MOCK_BACKEND": "true",
    "LOOM_POOLMGR_LOCAL_HOST": "poolmgr",
    "LOOM_POOLMGR_ALLOW_CIDRS": "10.214.0.0/24",
}
M4_NAMES = (
    "LOOM_CLOUD",
    "LOOM_POOLMGR_LEASE_BUCKET",
    "LOOM_POOLMGR_PROXY_BUNDLE",
    "LOOM_POOLMGR_SSH_KEY",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_DEFAULT_REGION",
    "AWS_EC2_METADATA_DISABLED",
)
M4_SECRETS = ("poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer")


def m4_site(**over: Any) -> dict[str, Any]:
    """The site parameter with M4's keys (site.tf); `None` drops a key."""
    return site(**{"elastic_ip": ELASTIC_IP, "lease_bucket": LEASE_BUCKET, **over})


def ssh_pair() -> tuple[str, str]:
    """(OpenSSH private key, public key line) of a fresh ed25519 key, as `secrets init`
    stores them."""
    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return private, public.decode() + " loom-poolmgr"


def m4_values() -> dict[str, str]:
    """Values for the three M4 containers: the manager's RunPod key, SSH key and the lease
    writer's access key."""
    private, public = ssh_pair()
    return {
        "poolmgr-runpod-key": "rpa_" + secrets.token_hex(20).upper(),
        "poolmgr-ssh": json.dumps({"private_key": private, "public_key": public}),
        "poolmgr-lease-writer": json.dumps(
            {
                "access_key_id": "AKIA" + secrets.token_hex(8).upper(),
                "secret_access_key": secrets.token_urlsafe(30),
            }
        ),
    }


def m4_store(**over: str | None) -> dict[str, str | None]:
    """`full_store()` plus the M4 containers with values; `over` replaces some."""
    store = full_store()
    store.update(m4_values())
    store.update(over)
    return store


def bundle_bytes() -> bytes:
    """A stand-in for the pod proxy bundle (the deploy checks its sha256, never its
    contents; the manager checks it against the lock)."""
    return b"loom-podproxy-bundle stand-in " + secrets.token_bytes(64)


def publish_m4(
    box: Box,
    sha: str,
    *,
    bundle: bytes | None = None,
    manifest_over: dict[str, Any] | None = None,
    files_over: dict[str, bytes] | None = None,
) -> bytes:
    """Publish `sha` as the M4 images workflow does: the deploy bundle carries the pod
    proxy bundle at `BUNDLE_PATH` and the manifest's `podproxy_bundle` names it. Returns
    the bundle's bytes."""
    data = bundle if bundle is not None else bundle_bytes()
    files = {**deploy_files(), BUNDLE_PATH: data, **(files_over or {})}
    manifest = {
        "podproxy_bundle": {"path": BUNDLE_PATH, "sha256": hashlib.sha256(data).hexdigest()},
        **(manifest_over or {}),
    }
    box.publish(sha, bundle_files=files, manifest_over=manifest)
    return data


def set_live_pods(box: Box, rows: list[list[str]] | None, *, exit_code: int = 0) -> None:
    """What `docker compose exec poolmgr python -c <live pods>` prints: the marked line with
    `rows`, or nothing (`None`), and its exit code."""
    cfg = box.load_docker()
    cfg.setdefault("exec_stdout", {})["poolmgr"] = (
        "" if rows is None else "loom-live-pods " + json.dumps(rows) + "\n"
    )
    cfg.setdefault("exec_exit", {})["poolmgr"] = exit_code
    box.docker_cfg = cfg
    box.save_docker()


def queue_live_pods(box: Box, *answers: list[list[str]] | None) -> None:
    """The next reads of serving_pods, in order, each `rows` (exit 0) or `None` (nothing
    printed, exit 1); after them, what `set_live_pods` set."""
    cfg = box.load_docker()
    cfg.setdefault("exec_queue", {})["poolmgr"] = [
        ["", 1] if rows is None else ["loom-live-pods " + json.dumps(rows) + "\n", 0]
        for rows in answers
    ]
    box.docker_cfg = cfg
    box.save_docker()
