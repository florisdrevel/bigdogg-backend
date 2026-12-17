"""Unread count uses a HEAD count request (no rows transferred) with a
fallback to the old GET; the list limit is clamped, default unchanged."""
from types import SimpleNamespace

import httpx
import postgrest

from app.routers import notifications as notif
from tests.fake_supabase import FakeSupabase


def _client(handler):
    http = httpx.Client(base_url="https://x.supabase.co/rest/v1", transport=httpx.MockTransport(handler))
    return postgrest.SyncPostgrestClient("https://x.supabase.co/rest/v1", http_client=http)


def _use(monkeypatch, db):
    monkeypatch.setattr(notif, "supabase", SimpleNamespace(table=db.table))
    monkeypatch.setattr(notif, "get_user_id", lambda _r: "user-A")


async def test_unread_count_sends_head_with_exact_count(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers={"content-range": "*/7"}, content=b"")

    _use(monkeypatch, _client(handler))
    assert await notif.unread_count(SimpleNamespace()) == {"count": 7}
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "HEAD"
    assert "count=exact" in req.headers["prefer"]
    assert req.url.params["user_id"] == "eq.user-A"
    assert req.url.params["read_at"] == "is.null"


async def test_unread_count_falls_back_to_get_without_count(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(200, content=b"")
        return httpx.Response(200, headers={"content-range": "0-2/3"}, json=[{"id": 1}, {"id": 2}, {"id": 3}])

    _use(monkeypatch, _client(handler))
    assert await notif.unread_count(SimpleNamespace()) == {"count": 3}
    assert seen == ["HEAD", "GET"]


async def test_unread_count_falls_back_when_head_errors(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(405, content=b"")
        return httpx.Response(200, headers={"content-range": "0-0/1"}, json=[{"id": 1}])

    _use(monkeypatch, _client(handler))
    assert await notif.unread_count(SimpleNamespace()) == {"count": 1}
    assert seen == ["HEAD", "GET"]


async def test_unread_count_still_zero_on_total_failure(monkeypatch):
    _use(monkeypatch, _client(lambda _r: httpx.Response(500, content=b"")))
    assert await notif.unread_count(SimpleNamespace()) == {"count": 0}


def _rows(n):
    return [{"id": f"n{i}", "user_id": "user-A", "created_at": f"2026-01-{i % 28 + 1:02d}"} for i in range(n)]


async def test_list_limit_default_and_clamp(monkeypatch):
    _use(monkeypatch, FakeSupabase({"notifications": _rows(260)}))
    req = SimpleNamespace()
    assert len((await notif.list_notifications(req))["notifications"]) == 50
    assert len((await notif.list_notifications(req, limit=1))["notifications"]) == 1
    assert len((await notif.list_notifications(req, limit=10_000))["notifications"]) == notif.LIST_LIMIT_MAX
    assert len((await notif.list_notifications(req, limit=-5))["notifications"]) == 1
