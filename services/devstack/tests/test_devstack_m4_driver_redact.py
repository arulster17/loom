"""`loom-m4-acceptance` never prints or records the AWS account id (docs/phase1-m4-spec.md
§4 C0, §7 "Secrets"). A failed S3 or STS call's message names the lease writer's ARN
(`arn:aws:iam::<account id>:user/...`) and the bucket (`loom-platform-leases-<account
id>`, infra/aws/platform/s3.tf); a script piped into the poolmgr container that lets one
escape prints it in its traceback, which `PoolmgrExec` turns into the item's note. One
redaction covers every script (`m4_session.redact` in `PoolmgrExec._run`), and the driver
applies it again to every note and stop detail it prints or records.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from devstack_m4_driver_kit import make_ctx

from loom_devstack import m4_acceptance as m4
from loom_devstack.acceptance import AcceptanceError, ItemResult
from loom_devstack.m4_session import PoolmgrExec, SessionCtx, SessionStop, redact

ACCOUNT = "123456789012"
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "<stdin>", line 360, in lease_prefix\n'
    "botocore.exceptions.ClientError: An error occurred (AccessDenied) when calling the"
    f" ListObjectsV2 operation: User: arn:aws:iam::{ACCOUNT}:user/loom-poolmgr-lease-writer"
    " is not authorized to perform: s3:ListBucket on resource:"
    f" arn:aws:s3:::loom-platform-leases-{ACCOUNT} because no identity-based policy allows"
    " the s3:ListBucket action\n"
)


def test_redact_keeps_the_resource_and_drops_the_account_id() -> None:
    got = redact(TRACEBACK)
    assert ACCOUNT not in got
    assert "User: user/loom-poolmgr-lease-writer is not authorized" in got
    assert "loom-platform-leases-<account>" in got
    assert redact(f"arn:aws:sts::{ACCOUNT}:assumed-role/loom-platform/i-0abc") == (
        "assumed-role/loom-platform/i-0abc"
    )
    # Other numbers stay: shorter and longer runs, ids with letters.
    keep = "pod 1764590000123 waited 300 s, 12345678901 bytes, row-abc123456789012x"
    assert redact(keep) == keep.replace("abc123456789012x", "abc<account>x")
    assert redact("1764590000123") == "1764590000123"


def failing(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
    if argv[1] == "ps":
        return 0, "cid-poolmgr\n", ""
    return 1, "", TRACEBACK


def test_a_failed_scripts_stderr_reaches_no_error_note_or_report(tmp_path: Path) -> None:
    """The finding's path: lease-prefix raises in the container, its traceback is the
    exec's stderr, and the item that called it fails with a note."""
    ctx, _ = make_ctx(tmp_path)
    ctx.poolmgr = PoolmgrExec("loom", runner=failing)
    with pytest.raises(AcceptanceError) as e:
        ctx.poolmgr.module("m4_pod_checks", "lease-prefix")
    assert ACCOUNT not in str(e.value) and "AccessDenied" in str(e.value)

    def item(c: SessionCtx, r: ItemResult) -> None:
        r.notes.append(f"raw: {TRACEBACK}")  # an item's own note is redacted too
        c.poolmgr.module("m4_pod_checks", "lease-prefix")

    res = m4.run_item(ctx, "c18", item)
    assert res.status == "FAIL"
    assert res.notes and all(ACCOUNT not in n for n in res.notes)
    assert ACCOUNT not in json.dumps(ctx.report.to_json(), default=str)


def test_a_long_stderr_cut_inside_the_account_id_leaks_no_digits() -> None:
    """`PoolmgrExec` keeps only the end of a long stderr: it must redact before it cuts,
    or a cut inside the ARN leaves account digits no pattern matches any more."""
    arn = f"arn:aws:iam::{ACCOUNT}:user/loom-poolmgr-lease-writer"
    tail = arn[arn.index(ACCOUNT) + 4 :] + " is not authorized\n"
    err = "x" * 1000 + arn[: arn.index(ACCOUNT) + 4] + tail + "y" * (500 - len(tail))

    def runner(argv: Sequence[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        return 1, "", err

    with pytest.raises(AcceptanceError) as e:
        PoolmgrExec("loom", runner=runner, container_id="c")._run(["exec", "c", "python"])
    assert ACCOUNT[4:] not in str(e.value)


@pytest.mark.parametrize("stop", [True, False])
def test_a_stop_detail_never_holds_the_account_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stop: bool
) -> None:
    ctx, _ = make_ctx(tmp_path)

    def c0(c: SessionCtx, r: ItemResult) -> None:
        pass

    def boom(c: SessionCtx) -> None:
        if stop:
            raise SessionStop("error", TRACEBACK)
        raise RuntimeError(TRACEBACK)

    table = m4.ItemTable(items={"c0": c0, "c18": c0}, companions={}, c4_open=None, c4_close=None)  # type: ignore[arg-type]
    m4.run_session(ctx, ["c0"], table, setup=boom)
    assert ctx.report.stop is not None
    assert ACCOUNT not in ctx.report.stop["detail"]
    assert ACCOUNT not in capsys.readouterr().out
