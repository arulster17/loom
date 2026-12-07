"""What a client sees through a pool-manager restart (PR #82's review, 2026-12-06;
docs/phase1-contracts.md §10 "Restart gap"). The pool hash goes through the states the
manager writes (services/poolmgr/tests/test_poolmgr_mgr_restart_retry_after.py):

1. the old manager stops and writes nothing: the hash still says `ready`, so requests are
   still routed to the running pod;
2. the new manager's first publish: `warming` / `adopting` / 15 s until the pod is
   re-keyed: a 503 `model_unavailable` "starting up" with `Retry-After: 15` for the 8B
   and the 70B alike (before: `cold` with the cold-start estimate, 240 s / 450 s), no
   wake, counted as `{state="warming", reason="adopting"}`;
3. adopted: `ready` again, routed.

A true cold pool (no hash, or `cold`) keeps the cold-start estimate and asks for a wake.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from gateway_testkit import replica, set_ready
from prometheus_client.parser import text_string_to_metric_families

from loom_platform.pool import REASON_ADOPTING, PoolState, pool_key, set_pool, wake_key

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

MESSAGES = [{"role": "user", "content": "Say hello."}]
ADOPTING_S = 15  # the manager's ADOPTING_RETRY_AFTER_S
COLD_S = {"small": 240, "big": 450}  # the stack's cold-start estimates (8B, 70B)


async def _post(stack: Any, key: str, model: str) -> httpx.Response:
    async with httpx.AsyncClient() as c:
        return await c.post(
            f"{stack.url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "messages": MESSAGES, "max_tokens": 8},
            timeout=30,
        )


def _unavailable(stack: Any, model: str) -> dict[tuple[str, str], float]:
    """(state, reason) -> loom_gateway_model_unavailable_total for `model`."""
    out: dict[tuple[str, str], float] = {}
    text = stack.gateway.metrics.render().decode()
    for family in text_string_to_metric_families(text):
        for s in family.samples:
            if s.name == "loom_gateway_model_unavailable_total" and s.labels.get("model") == model:
                out[(s.labels["state"], s.labels["reason"])] = s.value
    return out


def _check_503(r: httpx.Response, retry_after: int) -> None:
    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == str(retry_after)
    err = r.json()["error"]
    assert err["code"] == "model_unavailable"
    assert "starting up" in err["message"]


@pytest.mark.parametrize("which", ["small", "big"])
async def test_a_restart_answers_a_short_retry_after_through_adoption(stack, which: str) -> None:
    model = getattr(stack, which)
    t = await stack.tenant()
    await stack.redis.delete(wake_key(model))
    reps = [replica(name, stack.ports[name], tls=stack.tls) for name in stack.engines]

    # 1. The old manager is gone; the hash it left still routes.
    r = await _post(stack, t.key, model)
    assert r.status_code == 200, r.text

    # 2. The new manager adopts the pod.
    await set_pool(stack.redis, PoolState(model, "warming", ADOPTING_S, reason=REASON_ADOPTING))
    for _ in range(2):
        _check_503(await _post(stack, t.key, model), ADOPTING_S)
    assert not await stack.redis.exists(wake_key(model)), "a 503 during adoption woke a pod"
    assert _unavailable(stack, model).get(("warming", REASON_ADOPTING)) == 2

    # 3. Adopted.
    await set_ready(stack.redis, model, reps)
    r = await _post(stack, t.key, model)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("which", ["small", "big"])
async def test_a_true_cold_pool_keeps_the_cold_start_estimate(stack, which: str) -> None:
    """No hash, or `cold` as the manager writes it with no pod to adopt (or after a failed
    adoption): the cold-start estimate, and a wake."""
    model = getattr(stack, which)
    t = await stack.tenant()
    await stack.redis.delete(pool_key(model), wake_key(model))
    _check_503(await _post(stack, t.key, model), COLD_S[which])
    assert await stack.redis.exists(wake_key(model))

    await stack.redis.delete(wake_key(model))
    await set_pool(stack.redis, PoolState(model, "cold", COLD_S[which]))
    _check_503(await _post(stack, t.key, model), COLD_S[which])
    assert await stack.redis.exists(wake_key(model))
    assert _unavailable(stack, model).get(("cold", "none")) == 2
