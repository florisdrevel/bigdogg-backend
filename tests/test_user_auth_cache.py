"""Shared get_user_id: same 401s as the per-router copies, successful
lookups cached briefly, and logout/password change/deletion evict."""
import base64
import hashlib
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import auth as auth_router
from app.routers import invoices as invoices_router
from app.routers import overview as overview_router
from app.services import user_auth


def _jwt(exp=None):
    payload = {"sub": "x"} if exp is None else {"sub": "x", "exp": exp}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"h.{body}.sig"


def _req(token=None, header="authorization"):
    return SimpleNamespace(headers={header: f"Bearer {token}"} if token else {})


@pytest.fixture
def gotrue(monkeypatch):
    calls = []
    users = {}

    def get_user(token):
        calls.append(token)
        if token not in users:
            raise RuntimeError("invalid JWT")
        return SimpleNamespace(user=SimpleNamespace(id=users[token], email="a@b.nl"))

    monkeypatch.setattr(user_auth, "supabase", SimpleNamespace(auth=SimpleNamespace(get_user=get_user)))
    return SimpleNamespace(calls=calls, users=users)


def test_routers_share_one_helper():
    assert invoices_router.get_user_id is user_auth.get_user_id
    assert overview_router.get_user_id is user_auth.get_user_id


def test_missing_header_detail_unchanged(gotrue):
    with pytest.raises(HTTPException) as exc:
        user_auth.get_user_id(_req())
    assert (exc.value.status_code, exc.value.detail) == (401, "Authorization header missing")
    assert gotrue.calls == []


def test_invalid_token_detail_unchanged_and_not_cached(gotrue):
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            user_auth.get_user_id(_req("bad"))
        assert (exc.value.status_code, exc.value.detail) == (401, "Invalid or expired token")
    assert gotrue.calls == ["bad", "bad"]


def test_user_none_is_401(monkeypatch):
    monkeypatch.setattr(user_auth, "supabase", SimpleNamespace(
        auth=SimpleNamespace(get_user=lambda _t: SimpleNamespace(user=None))))
    with pytest.raises(HTTPException) as exc:
        user_auth.get_user_id(_req("t"))
    assert exc.value.detail == "Invalid or expired token"


def test_success_is_cached_for_the_ttl(gotrue, monkeypatch):
    token = _jwt()
    gotrue.users[token] = "user-A"
    now = [1_000_000.0]
    monkeypatch.setattr(user_auth.time, "time", lambda: now[0])
    assert user_auth.get_user_id(_req(token)) == "user-A"
    assert user_auth.get_user_id(_req(token, header="Authorization")) == "user-A"
    assert len(gotrue.calls) == 1
    now[0] += user_auth.TOKEN_CACHE_TTL_SECONDS + 1
    assert user_auth.get_user_id(_req(token)) == "user-A"
    assert len(gotrue.calls) == 2


def test_cache_never_outlives_token_expiry(gotrue, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(user_auth.time, "time", lambda: now[0])
    token = _jwt(exp=now[0] + 10)
    gotrue.users[token] = "user-A"
    user_auth.get_user_id(_req(token))
    now[0] += 11
    del gotrue.users[token]
    with pytest.raises(HTTPException):
        user_auth.get_user_id(_req(token))


def test_cache_keys_are_hashes_and_bounded(gotrue, monkeypatch):
    monkeypatch.setattr(user_auth, "_MAX_ENTRIES", 3)
    for i in range(5):
        gotrue.users[f"tok{i}"] = f"user-{i}"
        user_auth.get_user_id(_req(f"tok{i}"))
    assert len(user_auth._cache) == 3
    assert hashlib.sha256(b"tok4").hexdigest() in user_auth._cache
    assert not any("tok" in k for k in user_auth._cache)


def test_forget_user_drops_all_their_tokens(gotrue):
    gotrue.users.update({"t1": "user-A", "t2": "user-A", "t3": "user-B"})
    for t in ("t1", "t2", "t3"):
        user_auth.get_user_id(_req(t))
    user_auth.forget_user("user-A")
    assert [uid for _, uid in user_auth._cache.values()] == ["user-B"]


async def test_logout_evicts_the_token(gotrue, monkeypatch):
    gotrue.users["USERJWT"] = "user-A"
    user_auth.get_user_id(_req("USERJWT"))
    monkeypatch.setattr(auth_router, "supabase", SimpleNamespace(auth=SimpleNamespace(
        admin=SimpleNamespace(sign_out=lambda *_a: None))))
    await auth_router.logout(_req("USERJWT"))
    del gotrue.users["USERJWT"]
    with pytest.raises(HTTPException):
        user_auth.get_user_id(_req("USERJWT"))


async def test_change_password_evicts_the_user(gotrue, monkeypatch):
    gotrue.users["T"] = "user-A"
    user_auth.get_user_id(_req("T"))
    fake_auth = SimpleNamespace(
        get_user=lambda _t: SimpleNamespace(user=SimpleNamespace(id="user-A", email="a@b.nl")),
        admin=SimpleNamespace(update_user_by_id=lambda *_a: None),
    )
    monkeypatch.setattr(auth_router, "supabase", SimpleNamespace(auth=fake_auth))
    monkeypatch.setattr(auth_router, "_verify_current_password", lambda *_a: None)
    monkeypatch.setattr(auth_router.resend.Emails, "send", lambda *_a, **_k: None)
    await auth_router.change_password(
        auth_router.ChangePasswordRequest(current_password="old-pass-1", new_password="new-pass-123"),
        _req("T"))
    assert user_auth._cache == {}
