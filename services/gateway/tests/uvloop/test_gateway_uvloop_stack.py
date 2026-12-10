"""The gateway's upstream read path on uvloop, production's event loop, through the whole
stack over real mTLS (the gateway, fake engines, the real pod proxy; Postgres and Redis).

The gateway reads pods through `loom_gateway.upstream_net` (httpcore over the loop's own
transports), so TLS runs in the loop's SSL transport: uvloop's own implementation in
production, asyncio's in the rest of the gateway's tests. The tests below are imported
unchanged from the modules named, and run again here on uvloop (this directory's
conftest). Each still runs on asyncio in its own module.

- Cuts and their bill: a pod stream cut mid-body by a TLS close (uvicorn's), a TCP FIN
  with no close_notify, or a reset; a stall cut at the request deadline; a cut before
  the first event retried; a client that hangs up closes the upstream. Bytes to the
  client, the usage event and the retry, on the loop backend and on httpcore's anyio
  backend as the reference (test_gateway_upstream_cuts.py, test_gateway_billing.py).
- A burst larger than the stream backlog limit, piled up unread behind a held reader,
  to a client that reads: not cut, every token delivered, a loop turn at least every
  READ_TURN_BYTES read (test_gateway_upstream_cuts.py).
- Certificate reload: a new client certificate or CA bundle used by new connections
  while an open stream finishes on its old one; a broken file keeps the old context
  (test_gateway_m3_cert_reload.py).
- TLS failures as logged: an untrusted pod is a trust failure, a refused connect is
  not; the trust probe and its positive control (test_gateway_b20_tls_reason.py).
- Connection reuse and the request log's upstream timing fields, through the fake engine
  and the real pod proxy; the drain after [DONE] (test_gateway_m4_conn_reuse.py).
"""

from __future__ import annotations

import asyncio

import pytest
import uvloop

# Imported so pytest collects them here as well; F401: used by collection only.
from test_gateway_b20_tls_reason import (  # noqa: F401
    test_a_trust_probe_against_a_trusted_server_says_the_control_failed,
    test_the_gateway_logs_a_refused_pod_without_a_trust_reason,
    test_the_gateway_logs_an_untrusted_pod_as_a_trust_failure,
    test_the_trust_probe_is_found_by_the_runbooks_filter,
)
from test_gateway_billing import (  # noqa: F401
    test_client_abort_bills_the_tokens_the_engine_sent,
    test_request_timeout_cuts_the_stream,
    test_retry_when_stream_dies_before_its_first_event,
    test_upstream_lost_mid_stream_is_not_retried,
)
from test_gateway_m3_cert_reload import (  # noqa: F401
    setup,
    test_a_file_that_fails_to_load_keeps_the_old_context_and_logs_an_error,
    test_new_ca_bundle_is_trusted_for_new_connections_while_an_open_stream_finishes,
    test_new_client_cert_is_used_for_new_connections_while_an_open_stream_finishes,
)
from test_gateway_m4_conn_reuse import (  # noqa: F401
    test_a_hung_body_after_done_is_closed_at_the_drain_bound,
    test_concurrent_streams_then_more_reuse_the_pool,
    test_data_after_done_is_capped,
    test_request_log_has_upstream_timing,
    test_sequential_streams_reuse_one_upstream_connection,
    test_streams_through_the_real_pod_proxy_reuse_one_connection,
)
from test_gateway_upstream_cuts import (  # noqa: F401
    test_a_burst_to_a_client_that_reads_is_not_cut,
    test_a_pod_cut_before_the_first_event_is_retried,
    test_a_pod_cut_mid_stream_is_upstream_lost_billed_and_not_retried,
    test_a_pod_that_stalls_mid_stream_is_cut_at_the_deadline,
)

pytestmark = [pytest.mark.postgres, pytest.mark.redis]


@pytest.fixture(autouse=True)
async def on_uvloop() -> None:
    """Every test here runs on uvloop (else this directory's conftest hook did not
    apply, and these would only repeat the asyncio runs)."""
    assert isinstance(asyncio.get_running_loop(), uvloop.Loop), asyncio.get_running_loop()
