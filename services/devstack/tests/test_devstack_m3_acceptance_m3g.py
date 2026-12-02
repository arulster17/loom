"""m3-g loads its payer org into Redis before the checkout, and the M3 runner prints each
item's notes (M3 Stage B: m3-g failed on "Redis credit != Postgres" for an org that had
never used the API, and the run showed no reason on screen).

Billing refreshes the Redis credit only for an org already loaded there
(`loom_platform.limiter.Limiter.set_credit`); the gateway loads an org at its first
request's reserve (contracts §8 step 3). No network: the web app, the SDK call and Redis
are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from loom_devstack import acceptance as m1
from loom_devstack import m3_acceptance as m3
from loom_devstack.acceptance import AcceptanceError, ItemResult, Report

ORG = "00000000-0000-0000-0000-0000000000aa"


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)


def fake_acc(redis: FakeRedis, calls: list[str]) -> Any:
    report = Report()

    def prompt() -> str:
        calls.append("prompt")
        return "Say something."

    return SimpleNamespace(stack=SimpleNamespace(), redis=redis, report=report, prompt=prompt)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeRedis, list[str], dict[str, bool]]:
    """Fakes for the web app's key form and the SDK call; `loads["org"]` says whether the
    request loads the org into Redis (what the real gateway does)."""
    redis, calls, loads = FakeRedis(), [], {"org": True}

    def ensure_ready(stack: object, r: object, model: str) -> float:
        calls.append(f"ready {model}")
        return 0.0

    def create_key(b: object, name: str) -> str:
        calls.append(f"key {name}")
        return "loom_sk_test_m3g"

    def openai_client(stack: object, key: str) -> str:
        calls.append(f"client {key}")
        return "client"

    def sdk_chat(client: object, model: str, prompt: str, *, stream: bool, max_tokens: int) -> None:
        calls.append(f"chat {model} stream={stream} max_tokens={max_tokens}")
        if loads["org"]:
            redis.data[m1.org_key(ORG, "credit")] = b"5000000"

    monkeypatch.setattr(m1, "ensure_ready", ensure_ready)
    monkeypatch.setattr(m1, "create_key", create_key)
    monkeypatch.setattr(m1, "openai_client", openai_client)
    monkeypatch.setattr(m1, "sdk_chat", sdk_chat)
    return redis, calls, loads


def test_one_cheap_request_with_a_new_key_loads_the_org(api: Any) -> None:
    redis, calls, _ = api
    acc = fake_acc(redis, calls)
    m3.M3Acceptance.use_the_api(acc, cast(m1.Browser, object()), ORG)
    model = m1.MODELS[0]
    assert calls == [
        f"ready {model}",
        "key m3-g",
        "client loom_sk_test_m3g",
        "prompt",
        f"chat {model} stream=False max_tokens=1",
    ]
    assert "loom_sk_test_m3g" in acc.report.canaries  # the key is a log canary (m3-i)


def test_an_org_still_not_in_redis_after_the_request_fails(api: Any) -> None:
    redis, calls, loads = api
    loads["org"] = False
    with pytest.raises(AcceptanceError, match="not in Redis"):
        m3.M3Acceptance.use_the_api(fake_acc(redis, calls), cast(m1.Browser, object()), ORG)


class Checkout(Exception):
    pass


def test_m3_g_uses_the_api_before_the_checkout() -> None:
    steps: list[str] = []

    def checkout(b: object, amount: str) -> str:
        steps.append(f"checkout {amount}")
        raise Checkout

    acc = SimpleNamespace(
        signup_and_approve=lambda who: (steps.append(f"signup {who}"), ("browser", ORG))[1],
        use_the_api=lambda b, org: steps.append(f"api {b} {org}"),
        db=SimpleNamespace(balance=lambda org: (5_000_000, 0, 5_000_000)),
        checkout=checkout,
    )
    with pytest.raises(Checkout):
        m3.M3Acceptance.item_m3_g(cast(m3.M3Acceptance, acc), ItemResult("m3-g", "t"))
    assert steps == ["signup payer", f"api browser {ORG}", "checkout 10"]


def test_the_runner_prints_each_items_notes(capsys: pytest.CaptureFixture[str]) -> None:
    def item_m3_x(res: ItemResult) -> None:
        res.notes.append("a note")
        raise AcceptanceError("Redis credit != Postgres")

    closed: list[bool] = []
    acc = SimpleNamespace(item_m3_x=item_m3_x, close=lambda: closed.append(True))
    report = Report()
    m3.run(cast(m3.M3Acceptance, acc), ["m3-x"], report)
    out = capsys.readouterr().out
    assert "   FAIL (" in out
    assert "   note: a note\n" in out
    assert "   note: AcceptanceError: Redis credit != Postgres\n" in out
    assert out.index("FAIL (") < out.index("note: a note")
    assert [r.status for r in report.items] == ["FAIL"] and closed == [True]
