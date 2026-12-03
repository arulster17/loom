"""Piped into the poolmgr container by `loom-m4-acceptance` (`PoolmgrExec.module`), never
run on the driver's side (docs/phase1-m4-spec.md §7 "Secrets"). The container holds the
manager's RunPod key (`RUNPOD_API_KEY`), SSH key and the pod CA; this script uses them
there and prints only what is not secret: counts, pod ids and names, booleans.

    python - env-set                 # M4_DATA: variable names -> {"NAME": bool}
    python - list-pods               # [{"id", "name", "desiredStatus": v2 `status`}]
    python - terminate <pod id>      # RunpodApi.terminate_pod (§3's fallback, C6, C15)
    python - preflight               # C0: P3, P6-P10 as booleans; mock backend, LOOM_ENV=dev
    python - lease-check             # C0: the lease writer check (P9), as below

`list-pods` prints every pod on the account, newest first, from every page of RunPod's
REST v2 listing (`RunpodApi.list_pods`; a failed page fails the command, never a partial
list). v2 names a pod's state `status` (`RUNNING`, `EXITED`, `TERMINATED`, `ERROR`, ...);
the script prints it under the key `desiredStatus`, the v1 name that the driver
(`m4_session`, `m4_items_usage`) and the M4 reports keep
(docs/runpod-v2-migration-spec.md D6). `terminate` is `DELETE /v2/pods/{id}` through
`RunpodApi.terminate_pod` (GraphQL `podTerminate` when REST refuses the key); a pod already
gone (404 `pod not found`) is success, any other error fails the command.

`M4_DATA` is defined by the driver at the top of the program text (stdin), so data never
travels in argv. Standard library only, except `loom_bench`'s `RunpodApi`, `pydantic` and
`boto3`, which the poolmgr image has (the manager uses them).

`lease-check` is `infra/aws/platform/README.md`'s "Live check" (spec §4 C0): with the
manager's own environment (the writer's credentials file, no instance metadata, no key
variables), STS `GetCallerIdentity` must name the IAM user `loom-poolmgr-lease-writer`
(the instance role keeps M3's lease rights, so only the caller proves whose key it is), a
put, a list of the prefix that shows it, a get, a delete and a second delete of
`serving/leases/m4-check` succeed, and a put outside the prefix is refused. It prints the
caller (the ARN's resource part, `user/loom-poolmgr-lease-writer`: never the ARN, which
holds the account id), the steps (`ok` or an error code) and the problems; never a key,
and never a botocore message (it names the ARN or the bucket, both with the account id).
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


def aws_error(e: BaseException) -> str:
    """A failed AWS call as its error code (`AccessDenied`), else the exception's type;
    never its message, which can name the caller's ARN or the bucket (the account id)."""
    resp = getattr(e, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        if code:
            return str(code)
    return type(e).__name__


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
    except ImportError as e:
        problems.append(f"boto3: {type(e).__name__}")
        return out
    # Every AWS call below reports only its error code or the exception's type
    # (`aws_error`): a botocore message names the caller's ARN or the bucket, and both
    # hold the account id.
    try:
        session = boto3.session.Session()
        creds = session.get_credentials()
        out["credentials_method"] = None if creds is None else creds.method
        arn = str(session.client("sts").get_caller_identity()["Arn"])
    except Exception as e:
        problems.append(f"sts get-caller-identity: {aws_error(e)}")
        return out
    caller = arn_resource(arn)
    out["caller"] = caller
    if caller != LEASE_WRITER or not arn.startswith("arn:") or ":iam::" not in arn:
        problems.append(f"the caller is {caller}, not the IAM user loom-poolmgr-lease-writer")
        return out
    try:
        s3 = session.client("s3")
    except Exception as e:
        problems.append(f"s3 client: {aws_error(e)}")
        return out

    def listed() -> None:
        # lease-record and C18 list under the prefix (the writer's ListBucket is granted
        # on serving/leases/* only): the key just put must be listed.
        page = s3.list_objects_v2(Bucket=bucket, Prefix=LEASE_CHECK_KEY)
        if not any(o.get("Key") == LEASE_CHECK_KEY for o in page.get("Contents") or []):
            raise LookupError("not listed")

    steps = (
        ("put", lambda: s3.put_object(Bucket=bucket, Key=LEASE_CHECK_KEY, Body=b"")),
        ("list", listed),
        ("get", lambda: s3.get_object(Bucket=bucket, Key=LEASE_CHECK_KEY)["Body"].read()),
        ("delete", lambda: s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_KEY)),
        ("delete_again", lambda: s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_KEY)),
    )
    for name, call in steps:
        try:
            call()
            out["steps"][name] = "ok"
        except Exception as e:
            out["steps"][name] = aws_error(e)
            problems.append(f"{name} of {LEASE_CHECK_KEY}: {out['steps'][name]}")
            return out
    try:
        s3.put_object(Bucket=bucket, Key=LEASE_CHECK_OUTSIDE, Body=b"")
    except Exception as e:
        code = aws_error(e)
        out["steps"]["put_outside"] = code
        if code != "AccessDenied":
            problems.append(f"a put outside serving/leases/ answered {code}, not AccessDenied")
    else:
        out["steps"]["put_outside"] = "ok"
        problems.append("the lease writer can put outside serving/leases/")
        try:
            s3.delete_object(Bucket=bucket, Key=LEASE_CHECK_OUTSIDE)
        except Exception:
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
                        # v2 `status` under the v1 key the driver reads (spec D6)
                        "desiredStatus": p.get("status"),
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
