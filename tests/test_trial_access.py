"""Trial users may use the core product; costly AI is capped; expired users are blocked."""
from datetime import datetime, timezone, timedelta

import pytest
from fastapi import HTTPException

from app.routers import subscription as sub
from app.services import ai_quota
from tests.fake_supabase import FakeSupabase


def _iso(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _setup(monkeypatch, row, usage_count=0, lang="nl"):
    fake = FakeSupabase({
        "subscriptions": [dict(user_id="u1", **row)] if row is not None else [],
        "ai_usage": [{"user_id": "u1", "completion_tokens": 10, "created_at": _iso(0)} for _ in range(usage_count)],
        "user_profiles": [{"id": "u1", "language": lang}],
    })
    from app.routers import notifications
    for mod in (sub, ai_quota, notifications):
        monkeypatch.setattr(mod, "supabase", fake)
    return fake


@pytest.mark.parametrize("row,tier", [
    ({"status": "active"}, "paid"),
    ({"status": "trial", "trial_ends_at": _iso(5)}, "trial"),
    ({"status": "trial", "trial_ends_at": _iso(-1)}, None),
    ({"status": "trial", "trial_ends_at": None}, None),
    ({"status": "expired", "bonus_active_until": _iso(3)}, "paid"),
    ({"status": "expired", "bonus_active_until": _iso(-3)}, None),
    ({"status": "trial", "trial_ends_at": "garbage"}, None),
    (None, None),
])
def test_access_tier(monkeypatch, row, tier):
    _setup(monkeypatch, row)
    assert sub.get_access_tier("u1") == tier


def test_trial_can_use_core_features_but_not_paid_only(monkeypatch):
    _setup(monkeypatch, {"status": "trial", "trial_ends_at": _iso(10)})
    assert sub.require_active_access("u1") == "trial"
    with pytest.raises(HTTPException) as e:
        sub.require_active_paid("u1")
    assert e.value.status_code == 403


def test_expired_trial_blocked_everywhere(monkeypatch):
    _setup(monkeypatch, {"status": "trial", "trial_ends_at": _iso(-2)})
    for fn in (sub.require_active_access, sub.require_active_paid):
        with pytest.raises(HTTPException) as e:
            fn("u1")
        assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        ai_quota.require_ai_access("u1", "parse-invoice")
    assert e.value.status_code == 403


def test_trial_ai_allowance(monkeypatch):
    _setup(monkeypatch, {"status": "trial", "trial_ends_at": _iso(10)},
           usage_count=ai_quota.TRIAL_DAILY_CALL_LIMIT - 1)
    assert ai_quota.require_ai_access("u1", "parse-invoice") == "trial"
    _setup(monkeypatch, {"status": "trial", "trial_ends_at": _iso(10)},
           usage_count=ai_quota.TRIAL_DAILY_CALL_LIMIT, lang="en")
    with pytest.raises(HTTPException) as e:
        ai_quota.require_ai_access("u1", "parse-invoice")
    assert e.value.status_code == 429 and "trial" in e.value.detail


def test_paid_user_not_limited_by_trial_cap(monkeypatch):
    _setup(monkeypatch, {"status": "active"}, usage_count=ai_quota.TRIAL_DAILY_CALL_LIMIT + 5)
    assert ai_quota.require_ai_access("u1", "parse-invoice") == "paid"
