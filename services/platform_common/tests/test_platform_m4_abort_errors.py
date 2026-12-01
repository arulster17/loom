"""`errors.client_too_slow()`: the error chunk of a stream the gateway cut because the
client stopped reading (docs/phase1-contracts.md §9 "Stream reading", §11). It is only
ever sent as a stream's last error chunk, before `data: [DONE]`."""

from __future__ import annotations

import json

from loom_platform import errors


def test_client_too_slow_fields() -> None:
    e = errors.client_too_slow()
    assert (e.status, e.type, e.code, e.param) == (
        400,
        "invalid_request_error",
        "client_too_slow",
        None,
    )
    assert e.message == (
        "The stream was ended because the client stopped reading; the tokens generated "
        "so far are billed."
    )
    assert e.headers == {}


def test_client_too_slow_sse_chunk() -> None:
    chunk = errors.client_too_slow().sse_chunk()
    assert chunk.startswith(b"data: ") and chunk.endswith(b"\n\n")
    assert json.loads(chunk[6:]) == {
        "error": {
            "message": errors.client_too_slow().message,
            "type": "invalid_request_error",
            "param": None,
            "code": "client_too_slow",
        }
    }
