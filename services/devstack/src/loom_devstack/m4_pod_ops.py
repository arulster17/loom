"""Piped into the poolmgr container by `loom-m4-acceptance` (`PoolmgrExec.module`), never
run on the driver's side (docs/phase1-m4-spec.md §7 "Secrets"). The container holds the
manager's RunPod key (`RUNPOD_API_KEY`), SSH key and the pod CA; this script uses them
there and prints only what is not secret: counts, pod ids and names, booleans.

    python - env-set                 # M4_DATA: variable names -> {"NAME": bool}
    python - list-pods               # RunPod's pods: [{"id", "name", "desiredStatus"}]
    python - terminate <pod id>      # RunpodApi.terminate_pod (§3's fallback, C6, C15)
    python - preflight               # C0: P3, P6-P10 as booleans; mock backend, LOOM_ENV=dev
    python - lease-check             # C0: the lease writer check (P9), as below

`M4_DATA` is defined by the driver at the top of the program text (stdin), so data never
travels in argv. Standard library only, except `loom_bench`'s `RunpodApi`, `pydantic` and
`boto3`, which the poolmgr image has (the manager uses them).

`lease-check` is `infra/aws/platform/README.md`'s "Live check" (spec §4 C0): with the
manager's own environment (the writer's credentials file, no instance metadata, no key
variables), STS `GetCallerIdentity` must name the IAM user `loom-poolmgr-lease-writer`
(the instance role keeps M3's lease rights, so only the caller proves whose key it is), a
put, get, delete and second delete of `serving/leases/m4-check` succeed, and a put outside
the prefix is refused. It prints the caller (the ARN's resource part,
`user/loom-poolmgr-lease-writer`: never the ARN, which holds the account id), the steps
and the problems; never a key.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from typing import Any

M4_DATA: Any  # defined by the driver above this text (m4_session.with_data)


def _set(name: str) -> bool:
    return bool((os.environ.get(name) or "").strip())


def _api() -> Any:
    from pydantic import SecretStr

    from loom_bench.providers.runpod_api import RunpodApi

    key = os.environ.get("RUNPOD_API_KEY") or ""
    if not key:
        raise SystemExit("RUNPOD_API_KEY is not set in the poolmgr container")
    return RunpodApi(SecretStr(key), user_agent="loom-m4-acceptance")


def _file_mode(path: str | None) -> str | None:
    """The file's permission bits as octal, or None when it is missing."""
    if not path or not os.path.isfile(path):
        return None
    return oct(stat.S_IMODE(os.stat(path).st_mode))


def preflight() -> dict[str, Any]:
    ssh_key = os.environ.get("LOOM_POOLMGR_SSH_KEY")
    bundle = os.environ.get("LOOM_POOLMGR_PROXY_BUNDLE")
    creds = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    return {
        "p3_ssh_client": shutil.which("ssh") is not None,
        "p6_runpod_key": _set("RUNPOD_API_KEY"),
        "p7_ssh_key_mode": _file_mode(ssh_key),
        "p8_proxy_bundle": bool(bundle) and os.path.isfile(bundle or ""),
        "p9_lease_credentials_mode": _file_mode(creds),
        "p10_lease_bucket": _set("LOOM_POOLMGR_LEASE_BUCKET"),
        "mock_backend": (os.environ.get("LOOM_POOLMGR_MOCK_BACKEND") or "").lower() == "true",
        # the dev compose stack (`rehearse --local`): provider local runs there without it
        "dev_env": (os.environ.get("LOOM_ENV") or "") == "dev",
        "serving_yaml": os.environ.get("LOOM_POOLMGR_SERVING_YAML") or "",
    }


LEASE_WRITER = "user/loom-poolmgr-lease-writer"
LEASE_CHECK_KEY = "serving/leases/m4-check"
LEASE_CHECK_OUTSIDE = "m4-check-outside"
CREDENTIALS_FILE = "/run/loom/secrets/poolmgr/aws-credentials"


def arn_resource(arn: str) -> str:
    """The ARN's resource part (`user/<name>`, `assumed-role/<role>/<session>`): what the
    report records of the caller, without the partition, service or account id."""
    parts = arn.split(":", 5)
    return parts[5] if len(parts) == 6 else "<not an ARN>"


def lease_check() -> dict[str, Any]:
    problems: list[str] = []
    out: dict[str, Any] = {"caller": None, "steps": {}, "problems": problems}
    env = os.environ
    if env.get("AWS_EC2_METADATA_DISABLED") != "true":
        problems.append("AWS_EC2_METADATA_DISABLED is not true in the poolmgr container")
    if env.get("AWS_SHARED_CREDENTIALS_FILE") != CREDENTIALS_FILE:
        problems.append(f"AWS_SHARED_CREDENTIALS_FILE is not {CREDENTIALS_FILE}")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_PROFILE"):
        if name in env:
            problems.append(f"{name} is set in the poolmgr container")
    bucket = env.get("LOOM_POOLMGR_LEASE_BUCKET") or ""
    if not bucket:
        problems.append("LOOM_POOLMGR_LEASE_BUCKET is not set")
        return out
    try:
        import boto3  # type: ignore[import-untyped]
        from botocore.exceptions import (  # type: ignore[import-untyped]
            BotoCoreError,
            ClientError,
        )
    except ImportError as e:
        problems.append(f"boto3: {e}")
        return out
    session = boto3.session.Session()
    creds = session.get_credentials()
    out["credentials_method"] = None if creds is None else creds.method
    try:
        arn = str(session.client("sts").get_caller_identity()["Arn"])
    except (BotoCoreError, ClientError) as e:
        problems.append(f"sts get-caller-identity: {type(e).__name__}")
        return out
    caller = arn_resource(arn)
    out["caller"] = caller
    if caller != LEASE_WRITER or not arn.startswith("arn:") or ":iam::" not in arn:
        problems.append(f"the caller is {caller}, not the IAM user loom-poolmgr-lease-writer")
        return out
    s3 = session.client("s3")
    steps = (
        ("put", lambda: s3.put_object(Bucket=bucket, Key=LEASE_CHECK_KEY, Body=b"")),
        ("get", lambda: s3.get_object(Bucket=bucket, Key=LEASE_CHECK_KEY)["Body"].read()),
        ("delete", lambda: s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_KEY)),
        ("delete_again", lambda: s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_KEY)),
    )
    for name, call in steps:
        try:
            call()
            out["steps"][name] = "ok"
        except (BotoCoreError, ClientError) as e:
            code = e.response["Error"].get("Code") if isinstance(e, ClientError) else None
            out["steps"][name] = code or type(e).__name__
            problems.append(f"{name} of {LEASE_CHECK_KEY}: {out['steps'][name]}")
            return out
    try:
        s3.put_object(Bucket=bucket, Key=LEASE_CHECK_OUTSIDE, Body=b"")
    except ClientError as e:
        code = e.response["Error"].get("Code")
        out["steps"]["put_outside"] = code
        if code != "AccessDenied":
            problems.append(f"a put outside serving/leases/ answered {code}, not AccessDenied")
    else:
        out["steps"]["put_outside"] = "ok"
        problems.append("the lease writer can put outside serving/leases/")
        try:
            s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_OUTSIDE)
        except ClientError:
            problems.append(f"delete {LEASE_CHECK_OUTSIDE} by hand")
    return out


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else ""
    if cmd == "env-set":
        names = M4_DATA  # noqa: F821
        print(json.dumps({n: _set(n) for n in names}))
    elif cmd == "list-pods":
        with _api() as api:
            pods = api.list_pods()
        print(
            json.dumps(
                [
                    {
                        "id": p.get("id"),
                        "name": p.get("name"),
                        "desiredStatus": p.get("desiredStatus"),
                    }
                    for p in pods
                ]
            )
        )
    elif cmd == "terminate":
        pod_id = argv[1]
        with _api() as api:
            api.terminate_pod(pod_id)
        print(json.dumps({"terminated": pod_id}))
    elif cmd == "preflight":
        print(json.dumps(preflight()))
    elif cmd == "lease-check":
        print(json.dumps(lease_check()))
    else:
        raise SystemExit(f"m4_pod_ops: unknown command {cmd!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
