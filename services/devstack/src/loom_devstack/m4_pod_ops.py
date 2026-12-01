"""Piped into the poolmgr container by `loom-m4-acceptance` (`PoolmgrExec.module`), never
run on the driver's side (docs/phase1-m4-spec.md §7 "Secrets"). The container holds the
manager's RunPod key (`RUNPOD_API_KEY`), SSH key and the pod CA; this script uses them
there and prints only what is not secret: counts, pod ids and names, booleans.

    python - env-set                 # M4_DATA: variable names -> {"NAME": bool}
    python - list-pods               # RunPod's pods: [{"id", "name", "desiredStatus"}]
    python - terminate <pod id>      # RunpodApi.terminate_pod (§3's fallback, C6, C15)
    python - preflight               # C0: P3, P6-P10 as booleans

`M4_DATA` is defined by the driver at the top of the program text (stdin), so data never
travels in argv. Standard library only, except `loom_bench`'s `RunpodApi` and `pydantic`,
which the poolmgr image has (the manager uses them).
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
        "serving_yaml": os.environ.get("LOOM_POOLMGR_SERVING_YAML") or "",
    }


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
    else:
        raise SystemExit(f"m4_pod_ops: unknown command {cmd!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
