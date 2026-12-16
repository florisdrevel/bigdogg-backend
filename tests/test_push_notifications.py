"""Invoice-paid and new-device-login push notifications.

Every invoice → paid path (Stripe webhook, manual status change, manual
bank link) must notify through `app.services.invoice_paid` exactly once
per transition, and a push failure must never break the status update.
A first-seen login device must trigger an in-app + push notification on
top of the existing email, without breaking login on failure.
"""
from types import SimpleNamespace
import pytest

from app.routers import auth as auth_router
from app.routers import banking, invoices, notifications, payments
from app.services import invoice_paid, tenant_db
from tests.fake_supabase import FakeSupabase


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase({
        "invoices": [
            {"id": "inv-sent", "user_id": "user-A", "status": "sent",
             "invoice_number": "2026-001", "total_incl_btw": 121.0, "client_name": "Acme BV"},
            {"id": "inv-overdue", "user_id": "user-A", "status": "overdue",
             "invoice_number": "2026-002", "total_incl_btw": 50.0, "client_name": "Beta"},
            {"id": "inv-draft", "user_id": "user-A", "status": "draft",
             "invoice_number": "2026-003", "total_incl_btw": 10.0, "client_name": "Gamma"},
            {"id": "inv-B", "user_id": "user-B", "status": "sent",
             "invoice_number": "B-1", "total_incl_btw": 10.0, "client_name": "Delta"},
        ],
        "user_profiles": [
            {"id": "user-A", "language": "nl"},
            {"id": "user-B", "language": "en"},
        ],
        "notifications": [],
        "bank_transaction_links": [],
        "user_devices": [],
    })
    for mod in (invoices, banking, payments, notifications, invoice_paid, tenant_db, auth_router):
        monkeypatch.setattr(mod, "supabase", fake)
    return fake


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "send_push_to_user",
                        lambda uid, **kw: sent.append((uid, kw)) or 1)
    return sent


def _req(body):
    async def _json():
        return body
    return SimpleNamespace(json=_json)


def _as_user(monkeypatch, uid):
    monkeypatch.setattr(invoices, "get_user_id", lambda _r: uid)
    monkeypatch.setattr(invoices, "require_active_access", lambda _u: "paid")


def _status(db, invoice_id):
    return next(r for r in db.rows("invoices") if r["id"] == invoice_id)["status"]


# ── (a) invoice paid ─────────────────────────────────────────

async def test_manual_sent_to_paid_sends_push_once(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-A")
    await invoices.update_status("inv-sent", _req({"status": "paid"}))
    await invoices.update_status("inv-sent", _req({"status": "paid"}))

    assert _status(db, "inv-sent") == "paid"
    assert len(pushes) == 1
    uid, kw = pushes[0]
    assert uid == "user-A"
    assert kw["body"].startswith("Acme BV heeft factuur 2026-001 betaald")
    assert kw["data"]["type"] == "invoice_paid"
    assert kw["data"]["invoice_id"] == "inv-sent"
    assert [n["type"] for n in db.rows("notifications")] == ["invoice_paid"]


async def test_overdue_to_paid_via_patch_notifies(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-A")
    await invoices.update_invoice("inv-overdue", _req({"status": "paid", "notes": "x"}))
    row = next(r for r in db.rows("invoices") if r["id"] == "inv-overdue")
    assert row["status"] == "paid" and row["notes"] == "x"
    assert len(pushes) == 1


async def test_draft_to_paid_does_not_notify(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-A")
    await invoices.update_status("inv-draft", _req({"status": "paid"}))
    assert _status(db, "inv-draft") == "paid"
    assert pushes == []


async def test_other_status_change_does_not_notify(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-A")
    await invoices.update_status("inv-sent", _req({"status": "overdue"}))
    assert _status(db, "inv-sent") == "overdue"
    assert pushes == []


async def test_cannot_mark_foreign_invoice_paid(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-A")
    await invoices.update_status("inv-B", _req({"status": "paid"}))
    assert _status(db, "inv-B") == "sent"
    assert pushes == []


async def test_english_user_gets_english_push(db, pushes, monkeypatch):
    _as_user(monkeypatch, "user-B")
    await invoices.update_status("inv-B", _req({"status": "paid"}))
    _, kw = pushes[0]
    assert kw["title"] == "You got paid! 💰"
    assert kw["body"].startswith("Delta paid invoice B-1")


async def test_push_failure_does_not_break_status_update(db, monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("fcm down")
    monkeypatch.setattr(notifications, "send_push_to_user", boom)
    monkeypatch.setattr(invoice_paid, "user_language", boom)
    _as_user(monkeypatch, "user-A")
    res = await invoices.update_status("inv-sent", _req({"status": "paid"}))
    assert res == {"message": "Status updated"}
    assert _status(db, "inv-sent") == "paid"


def test_webhook_repeated_events_notify_once(db, pushes):
    payments._mark_invoice_paid("inv-sent")
    payments._mark_invoice_paid("inv-sent")
    assert _status(db, "inv-sent") == "paid"
    assert len(pushes) == 1


async def test_manual_bank_link_notifies(db, pushes, monkeypatch):
    monkeypatch.setattr(banking, "get_user_id", lambda _r: "user-A")
    await banking.set_transaction_link("tx-1", _req({"link_type": "invoice", "linked_id": "inv-sent"}))
    assert _status(db, "inv-sent") == "paid"
    assert len(pushes) == 1


# ── (b) new-device login ─────────────────────────────────────

@pytest.fixture
def login_env(db, pushes, monkeypatch):
    emails = []
    monkeypatch.setattr(auth_router, "_send_new_device_email",
                        lambda *a: emails.append(a))
    monkeypatch.setattr(auth_router, "_ip_location", lambda _ip: "Amsterdam, Netherlands")
    monkeypatch.setattr(auth_router, "_run_in_background", lambda fn, *a: fn(*a))
    return emails


IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"


def test_new_device_sends_email_push_and_in_app(db, pushes, login_env):
    auth_router._record_login_and_maybe_notify("user-A", "a@b.nl", "1.2.3.4", IPHONE_UA)

    assert len(login_env) == 1
    assert len(pushes) == 1
    uid, kw = pushes[0]
    assert uid == "user-A"
    assert kw["title"] == "Nieuwe login op een nieuw apparaat"
    assert "een iPhone" in kw["body"] and "Amsterdam, Netherlands" in kw["body"]
    assert kw["data"]["type"] == "new_device_login"
    assert [n["type"] for n in db.rows("notifications")] == ["new_device_login"]


def test_known_device_does_not_notify(db, pushes, login_env):
    auth_router._record_login_and_maybe_notify("user-A", "a@b.nl", "1.2.3.4", IPHONE_UA)
    auth_router._record_login_and_maybe_notify("user-A", "a@b.nl", "5.6.7.8", IPHONE_UA)
    assert len(login_env) == 1
    assert len(pushes) == 1


def test_new_device_push_english(db, pushes, login_env):
    auth_router._record_login_and_maybe_notify("user-B", "b@b.nl", "1.2.3.4", IPHONE_UA)
    _, kw = pushes[0]
    assert kw["title"] == "New login on a new device"
    assert "an iPhone" in kw["body"]


def test_new_device_push_failure_is_swallowed(db, login_env, monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("down")
    monkeypatch.setattr(auth_router, "create_notification", boom)
    auth_router._record_login_and_maybe_notify("user-A", "a@b.nl", "1.2.3.4", IPHONE_UA)
    assert len(login_env) == 1
    assert len(db.rows("user_devices")) == 1
