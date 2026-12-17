"""Shared Anthropic client: calls run off the event loop, usage is
recorded, and parallel calls for one user cannot overrun the quota."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import ai_client, keyed_lock


class _FakeMessages:
    def __init__(self, delay=0.05):
        self.delay = delay
        self.calls = []
        self.threads = []

    def create(self, **kwargs):
        self.threads.append(threading.get_ident())
        self.calls.append(kwargs)
        time.sleep(self.delay)
        return SimpleNamespace(content=[SimpleNamespace(text="ok")], usage=None, model="m")


@pytest.fixture
def fake(monkeypatch):
    messages = _FakeMessages()
    monkeypatch.setattr(ai_client, "get_client", lambda: SimpleNamespace(messages=messages))
    usage = []
    monkeypatch.setattr(ai_client, "record_ai_usage", lambda uid, ep, msg: usage.append((uid, ep)))
    return SimpleNamespace(messages=messages, usage=usage)


def test_shared_client_settings(monkeypatch):
    monkeypatch.setattr(ai_client, "_client", None)
    client = ai_client.get_client()
    assert client is ai_client.get_client()
    assert client.max_retries == 1
    assert client.timeout == 60.0


async def test_runs_off_loop_and_records_usage(fake, monkeypatch):
    monkeypatch.setattr(ai_client, "require_ai_quota", lambda *_a, **_k: None)
    msg = await ai_client.create_message("u1", "parse-invoice", model="m", max_tokens=5, messages=[])
    assert msg.content[0].text == "ok"
    assert fake.messages.threads[0] != threading.get_ident()
    assert fake.messages.calls[0] == {"model": "m", "max_tokens": 5, "messages": []}
    assert fake.usage == [("u1", "parse-invoice")]
    assert keyed_lock._locks == {} and keyed_lock._refs == {}


async def test_timeout_override_is_passed_through(fake, monkeypatch):
    monkeypatch.setattr(ai_client, "require_ai_quota", lambda *_a, **_k: None)
    await ai_client.create_message("u1", "parse-statement", timeout=ai_client.LONG_TIMEOUT, model="m")
    assert fake.messages.calls[0]["timeout"] == 600.0


async def test_parallel_calls_for_one_user_respect_quota(fake, monkeypatch):
    remaining = {"n": 1}
    checks = []

    def quota(uid, ep, trial=False):
        checks.append(trial)
        if len(fake.usage) >= remaining["n"]:
            raise HTTPException(status_code=429, detail="limit")

    monkeypatch.setattr(ai_client, "require_ai_quota", quota)
    results = await asyncio.gather(
        *(ai_client.create_message("u1", "parse-receipt", trial=True, model="m") for _ in range(4)),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    limited = [r for r in results if isinstance(r, HTTPException) and r.status_code == 429]
    assert len(ok) == 1 and len(limited) == 3
    assert len(fake.messages.calls) == 1
    assert checks == [True] * 4
    assert keyed_lock._locks == {} and keyed_lock._refs == {}


async def test_different_users_run_concurrently(fake, monkeypatch):
    monkeypatch.setattr(ai_client, "require_ai_quota", lambda *_a, **_k: None)
    fake.messages.delay = 0.3
    start = time.monotonic()
    await asyncio.gather(*(ai_client.create_message(f"u{i}", "x", model="m") for i in range(4)))
    assert time.monotonic() - start < 0.9


async def test_event_loop_stays_responsive(fake, monkeypatch):
    monkeypatch.setattr(ai_client, "require_ai_quota", lambda *_a, **_k: None)
    fake.messages.delay = 0.3
    ticks = []

    async def ticker():
        for _ in range(5):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    await asyncio.gather(ai_client.create_message("u1", "x", model="m"), ticker())
    assert len(ticks) == 5 and ticks[-1] - ticks[0] < 0.25


async def test_failed_call_records_nothing_and_releases_lock(fake, monkeypatch):
    monkeypatch.setattr(ai_client, "require_ai_quota", lambda *_a, **_k: None)

    def boom(**_k):
        raise RuntimeError("upstream")

    fake.messages.create = boom
    with pytest.raises(RuntimeError):
        await ai_client.create_message("u1", "x", model="m")
    assert fake.usage == []
    assert keyed_lock._locks == {} and keyed_lock._refs == {}


async def test_route_keeps_quota_429_from_the_locked_recheck(monkeypatch):
    from tests.fake_supabase import FakeSupabase
    from app.routers import ai as ai_router

    monkeypatch.setattr(ai_router, "supabase", FakeSupabase({}))
    monkeypatch.setattr(ai_router, "get_user_id", lambda _r: "u1")
    monkeypatch.setattr(ai_router, "require_ai_access", lambda *_a: "trial")
    seen = {}

    async def limited(uid, ep, trial=False, **_k):
        seen["trial"] = trial
        raise HTTPException(status_code=429, detail="limit")

    monkeypatch.setattr(ai_router, "create_message", limited)
    with pytest.raises(HTTPException) as exc:
        await ai_router.parse_invoice_prompt(ai_router.PromptRequest(prompt="x"), SimpleNamespace())
    assert exc.value.status_code == 429
    assert seen["trial"] is True
