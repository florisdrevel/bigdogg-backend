"""The shared service-role client must never carry a user session.

supabase-py replaces the client's Authorization header with the user's JWT
on SIGNED_IN / TOKEN_REFRESHED. If login, register, refresh or the
password check ran on the shared client, every later DB/storage/admin call
would run as that user instead of the service role.
"""
import pathlib
import re
from types import SimpleNamespace

import pytest

from app.routers import auth as auth_router

SESSION_METHODS = r"(sign_in_with_password|sign_up|refresh_session|sign_out|set_session|verify_otp|exchange_code_for_session)"


def test_no_session_methods_on_shared_client_anywhere():
    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in app_dir.rglob("*.py"):
        text = path.read_text()
        for m in re.finditer(r"\bsupabase\.auth\." + SESSION_METHODS + r"\(", text):
            offenders.append(f"{path.name}: {m.group(0)}")
    assert offenders == []


async def test_login_uses_throwaway_client_and_leaves_shared_client_alone(monkeypatch):
    calls = []
    user = SimpleNamespace(id="u1", email="a@b.com", user_metadata={})
    session = SimpleNamespace(access_token="USERJWT", refresh_token="r")

    def fresh_client():
        def sign_in(creds):
            calls.append(creds["email"])
            return SimpleNamespace(user=user, session=session)
        return SimpleNamespace(auth=SimpleNamespace(sign_in_with_password=sign_in))

    def shared_must_not_sign_in(*_a, **_k):
        raise AssertionError("shared client used for sign-in")

    monkeypatch.setattr(auth_router, "new_auth_client", fresh_client)
    shared = auth_router.supabase
    monkeypatch.setattr(shared.auth, "sign_in_with_password", shared_must_not_sign_in, raising=False)
    try:
        await auth_router.login(auth_router.LoginRequest(email="a@b.com", password="x"),
                                SimpleNamespace(headers={}, client=SimpleNamespace(host="9.9.9.9")))
    except Exception:
        pass  # later steps (profile/device lookups) may fail on the fake; only the sign-in path matters
    assert calls == ["a@b.com"]


async def test_logout_does_not_touch_shared_session(monkeypatch):
    monkeypatch.setattr(auth_router.supabase.auth, "sign_out",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sign_out on shared client")),
                        raising=False)
    assert (await auth_router.logout(SimpleNamespace(headers={})))["message"]
