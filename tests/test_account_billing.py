"""Account deletion, logout revocation, webhook idempotency and the
atomic retention-offer / referral-bonus claims."""
import time
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import auth as auth_router
from app.routers import banking as banking_router
from app.routers import payments as payments_router
from app.routers import subscription as sub
from tests.fake_supabase import FakeSupabase, _Query


def _iso(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _req(token=None):
    return SimpleNamespace(headers={"authorization": f"Bearer {token}"} if token else {})


# ─── /auth/logout ─────────────────────────────────────────────

def _admin(sign_out):
    return SimpleNamespace(auth=SimpleNamespace(admin=SimpleNamespace(sign_out=sign_out)))


async def test_logout_revokes_only_this_session(monkeypatch):
    calls = []
    monkeypatch.setattr(auth_router, "supabase", _admin(lambda *a: calls.append(a)))
    res = await auth_router.logout(_req("USERJWT"))
    assert res == {"message": "Logged out successfully"}
    assert calls == [("USERJWT", "local")]


async def test_logout_without_token_makes_no_call(monkeypatch):
    calls = []
    monkeypatch.setattr(auth_router, "supabase", _admin(lambda *a: calls.append(a)))
    assert (await auth_router.logout(_req()))["message"]
    assert calls == []


async def test_logout_succeeds_when_revoke_fails(monkeypatch):
    def boom(*_a):
        raise RuntimeError("expired jwt")
    monkeypatch.setattr(auth_router, "supabase", _admin(boom))
    assert (await auth_router.logout(_req("OLDJWT")))["message"]


# ─── /auth/delete-account ─────────────────────────────────────

class _Bucket:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def list(self, folder, options):
        names = sorted(p.split("/", 1)[1] for p in self.store.files[self.name] if p.startswith(folder + "/"))
        if self.store.fail_list:
            raise RuntimeError("storage down")
        page = names[options["offset"]:options["offset"] + options["limit"]]
        return [{"name": n} for n in page]

    def remove(self, paths):
        self.store.removed.append((self.name, list(paths)))
        self.store.files[self.name] = [p for p in self.store.files[self.name] if p not in paths]


class _Storage:
    def __init__(self, files):
        self.files = files
        self.removed = []
        self.fail_list = False

    def from_(self, bucket):
        return _Bucket(self, bucket)


def _tenant_rows(uid, n):
    return {
        "invoices": [{"id": f"inv-{n}", "user_id": uid}],
        "invoice_lines": [{"id": f"il-{n}", "invoice_id": f"inv-{n}"}],
        "invoice_reminders": [{"invoice_id": f"inv-{n}"}],
        "quotes": [{"id": f"q-{n}", "user_id": uid}],
        "quote_lines": [{"id": f"ql-{n}", "quote_id": f"q-{n}"}],
        "product_groups": [{"id": f"g-{n}", "user_id": uid}],
        "product_group_items": [{"group_id": f"g-{n}", "product_id": f"p-{n}"}],
        "products": [{"id": f"p-{n}", "user_id": uid}],
        "accountant_invites": [{"token": f"tok-{n}", "user_id": uid}],
        "accountant_portal_access_log": [{"id": f"log-{n}", "token": f"tok-{n}"}],
        "referrals": [{"code": f"C{n}", "referrer_user_id": uid}],
        "referral_signups": [{"id": f"rs-{n}", "new_user_id": uid, "referrer_user_id": "someone"}],
        "user_profiles": [{"id": uid, "tl_access_token": None}],
        **{t: [{"id": f"{t}-{n}", "user_id": uid}] for t in [
            "expenses", "clients", "hours", "investments", "projects", "subscriptions",
            "client_invites", "notifications", "user_devices", "fcm_device_tokens",
            "bank_transactions", "bank_transaction_links", "ai_usage", "trip_registrations",
            "file_imports", "subscription_cancellation_events", "trial_warning_emails",
        ]},
    }


@pytest.fixture
def deletion(monkeypatch):
    tables = {}
    for uid, n in (("u1", 1), ("u2", 2)):
        for t, rows in _tenant_rows(uid, n).items():
            tables.setdefault(t, []).extend(rows)
    tables["subscriptions"][0]["stripe_subscription_id"] = "sub_1"
    fake = FakeSupabase(tables)
    fake.auth = SimpleNamespace(get_user=lambda _t: SimpleNamespace(user=SimpleNamespace(id="u1", email="a@b.nl")))
    fake.storage = _Storage({
        "receipts": ["u1/a.pdf", "u1/b.jpg", "u1/c.png", "u2/x.pdf"],
        "logos": ["u1/logo.png", "u2/logo.png"],
    })
    monkeypatch.setattr(auth_router, "supabase", fake)
    monkeypatch.setattr(auth_router, "_verify_current_password", lambda *_a: None)
    monkeypatch.setattr(auth_router.resend.Emails, "send", lambda *_a, **_k: None)

    state = {"cancelled": [], "revoked": [], "auth_deleted": [], "profile_at_revoke": None,
             "profile_at_auth_delete": None}
    monkeypatch.setattr(auth_router.stripe.Subscription, "cancel", lambda sid: state["cancelled"].append(sid))

    async def revoke(uid):
        state["profile_at_revoke"] = [r for r in fake.rows("user_profiles") if r["id"] == uid]
        state["revoked"].append(uid)
    monkeypatch.setattr(banking_router, "revoke_truelayer_token", revoke)

    def http_delete(url, **_k):
        state["profile_at_auth_delete"] = [r for r in fake.rows("user_profiles") if r["id"] == "u1"]
        state["auth_deleted"].append(url)
        return SimpleNamespace(status_code=200, text="")
    monkeypatch.setattr(auth_router.http_requests, "delete", http_delete)
    return fake, state


async def _delete():
    return await auth_router.delete_account(
        auth_router.DeleteAccountRequest(current_password="pw"), _req("JWT"))


async def test_delete_account_removes_every_tenant_row_and_file(deletion):
    fake, state = deletion
    assert await _delete() == {"message": "Account deleted successfully"}

    left = {t: rows for t, rows in fake._tables.items()
            if any("1" in str(v) for r in rows for v in r.values())}
    assert left == {}
    for t, rows in _tenant_rows("u2", 2).items():
        for row in rows:
            assert row in fake.rows(t), t

    assert fake.storage.files == {"receipts": ["u2/x.pdf"], "logos": ["u2/logo.png"]}
    assert state["cancelled"] == ["sub_1"]
    assert state["revoked"] == ["u1"]
    assert state["profile_at_revoke"], "TrueLayer revoke must run while the profile still exists"
    assert state["profile_at_auth_delete"] == []
    assert state["auth_deleted"] and state["auth_deleted"][0].endswith("/admin/users/u1")


async def test_delete_account_pages_storage_listing(deletion, monkeypatch):
    fake, _state = deletion
    monkeypatch.setattr(auth_router, "_STORAGE_PAGE", 2)
    monkeypatch.setattr(auth_router, "_DELETE_CHUNK", 2)
    await _delete()
    assert fake.storage.files["receipts"] == ["u2/x.pdf"]
    receipt_batches = [p for b, p in fake.storage.removed if b == "receipts"]
    assert receipt_batches == [["u1/a.pdf", "u1/b.jpg"], ["u1/c.png"]]


async def test_delete_account_best_effort_steps_never_block_auth_delete(deletion, monkeypatch):
    fake, state = deletion
    fake.storage.fail_list = True

    def cancel_fails(_sid):
        raise RuntimeError("stripe down")
    monkeypatch.setattr(auth_router.stripe.Subscription, "cancel", cancel_fails)

    async def revoke_fails(_uid):
        raise RuntimeError("truelayer down")
    monkeypatch.setattr(banking_router, "revoke_truelayer_token", revoke_fails)

    assert await _delete() == {"message": "Account deleted successfully"}
    assert state["auth_deleted"]
    assert not [r for r in fake.rows("user_profiles") if r["id"] == "u1"]


async def test_delete_account_still_requires_password(deletion, monkeypatch):
    def wrong(*_a):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    monkeypatch.setattr(auth_router, "_verify_current_password", wrong)
    fake, state = deletion
    with pytest.raises(HTTPException) as e:
        await _delete()
    assert e.value.status_code == 401
    assert state["auth_deleted"] == [] and fake.rows("invoices")


async def test_banking_disconnect_still_revokes_and_clears(monkeypatch):
    fake = FakeSupabase({"user_profiles": [{"id": "u1", "tl_access_token": "tok", "tl_provider_id": "x"}]})
    monkeypatch.setattr(banking_router, "supabase", fake)
    monkeypatch.setattr(banking_router, "get_user_id", lambda _r: "u1")
    monkeypatch.setattr(banking_router, "_decrypt_token", lambda v: v)
    posted = []

    class _Client:
        def __init__(self, **_k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_a): return False
        async def post(self, url, headers):
            posted.append((url, headers["Authorization"]))
    monkeypatch.setattr(banking_router.httpx, "AsyncClient", _Client)

    assert await banking_router.banking_disconnect(_req("JWT")) == {"success": True}
    assert posted and posted[0][0].endswith("/api/delete") and posted[0][1] == "Bearer tok"
    assert fake.rows("user_profiles")[0]["tl_access_token"] is None


# ─── Stripe event claims ──────────────────────────────────────

class _UniqueEvents(_Query):
    def execute(self):
        if self._insert_data is not None:
            if any(r["event_id"] == self._insert_data["event_id"] for r in self._rows):
                raise Exception("duplicate key value violates unique constraint (23505)")
        return super().execute()


class _EventsFake(FakeSupabase):
    fail = False

    def table(self, name):
        if name == "stripe_processed_events":
            if self.fail:
                raise Exception("connection reset")
            return _UniqueEvents(self._tables.setdefault(name, []))
        return super().table(name)


def test_claim_event_dedupes_and_raises_503_on_other_errors(monkeypatch):
    fake = _EventsFake()
    monkeypatch.setattr(payments_router, "supabase", fake)
    assert payments_router._claim_event("evt_1", "x") is True
    assert payments_router._claim_event("evt_1", "x") is False
    fake.fail = True
    with pytest.raises(HTTPException) as e:
        payments_router._claim_event("evt_2", "x")
    assert e.value.status_code == 503


@pytest.fixture
def sub_webhook(monkeypatch):
    fake = _EventsFake({"subscriptions": [
        {"user_id": "u1", "plan": "monthly", "status": "active", "stripe_customer_id": "cus_1"}]})
    monkeypatch.setattr(sub, "supabase", fake)
    monkeypatch.setattr(payments_router, "supabase", fake)
    monkeypatch.setattr(sub.settings, "stripe_webhook_secret", "whsec_test")
    holder = {}
    monkeypatch.setattr(sub.stripe.Webhook, "construct_event", lambda *_a: holder["event"])

    async def _body():
        return b"{}"

    async def send(event):
        holder["event"] = event
        return await sub.stripe_webhook(SimpleNamespace(body=_body, headers={"stripe-signature": "s"}))
    return fake, send


def _renewal(event_id="evt_r1"):
    return {"id": event_id, "type": "invoice.payment_succeeded", "data": {"object": {
        "customer": "cus_1", "billing_reason": "subscription_cycle"}}}


async def test_subscription_webhook_redelivery_books_expense_once(sub_webhook):
    fake, send = sub_webhook
    assert await send(_renewal()) == {"status": "ok"}
    assert await send(_renewal()) == {"status": "ok", "deduplicated": True}
    assert len(fake.rows("expenses")) == 1
    assert [r["event_id"] for r in fake.rows("stripe_processed_events")] == ["sub:evt_r1"]


async def test_subscription_webhook_not_blocked_by_payments_claim(sub_webhook):
    fake, send = sub_webhook
    assert payments_router._claim_event("evt_r1", "invoice.payment_succeeded") is True
    assert await send(_renewal()) == {"status": "ok"}
    assert len(fake.rows("expenses")) == 1


async def test_subscription_webhook_still_processes_when_claim_store_fails(sub_webhook):
    fake, send = sub_webhook
    fake.fail = True
    assert await send(_renewal()) == {"status": "ok"}
    assert len(fake.rows("expenses")) == 1


# ─── Retention offer ──────────────────────────────────────────

@pytest.fixture
def retention(monkeypatch):
    def setup(status, stripe_customer="cus_1", stripe_sub=None, events=None):
        fake = FakeSupabase({
            "subscriptions": [{"id": "s1", "user_id": "u1", "status": status, "plan": "monthly",
                               "stripe_customer_id": stripe_customer, "stripe_subscription_id": stripe_sub,
                               "created_at": _iso(-100)}],
            "subscription_cancellation_events": list(events or []),
        })
        monkeypatch.setattr(sub, "supabase", fake)
        monkeypatch.setattr(sub, "get_user_id", lambda _r: "u1")
        credits = []
        monkeypatch.setattr(sub.stripe.Customer, "create_balance_transaction",
                            lambda cid, **k: credits.append((cid, k["amount"])) or SimpleNamespace(id="cbtxn_1"))
        return fake, credits
    return setup


def _offer_rows(fake):
    return [r for r in fake.rows("subscription_cancellation_events") if r["outcome"] == "offer_accepted"]


async def test_active_subscriber_gets_offer_once(retention):
    fake, credits = retention("active")
    res = await sub.cancel_subscription(_req(), sub.CancelRequest(reason="too_expensive", accept_offer=True))
    assert res["outcome"] == "offer_accepted"
    assert credits == [("cus_1", -sub.PRICE_MONTHLY * sub.RETENTION_OFFER_MONTHS)]
    rows = _offer_rows(fake)
    assert len(rows) == 1 and rows[0]["stripe_reference"] == "cbtxn_1"


@pytest.mark.parametrize("status", ["trial", "expired"])
async def test_non_active_user_does_not_get_offer(retention, status):
    fake, credits = retention(status)
    res = await sub.cancel_subscription(_req(), sub.CancelRequest(reason="too_expensive", accept_offer=True))
    assert res["outcome"] == "cancelled"
    assert credits == [] and _offer_rows(fake) == []
    assert fake.rows("subscriptions")[0].get("bonus_active_until") is None


async def test_offer_claim_loses_to_concurrent_claim(retention):
    fake, _ = retention("active")
    assert sub._claim_retention_offer("u1", "other", None, "monthly")
    assert sub._claim_retention_offer("u1", "other", None, "monthly") is None
    assert len(_offer_rows(fake)) == 1


async def test_concurrent_offer_request_is_not_granted(retention, monkeypatch):
    fake, credits = retention("active")
    monkeypatch.setattr(sub, "_user_has_recent_offer", lambda _u: False)
    fake.rows("subscription_cancellation_events").append(
        {"id": "other", "user_id": "u1", "outcome": "offer_accepted", "happened_at": _iso(0)})
    with pytest.raises(HTTPException) as e:
        await sub.cancel_subscription(_req(), sub.CancelRequest(reason="too_expensive", accept_offer=True))
    assert e.value.status_code == 409
    assert credits == [] and [r["id"] for r in _offer_rows(fake)] == ["other"]


async def test_offer_claim_released_when_grant_fails(retention, monkeypatch):
    fake, _ = retention("active", stripe_customer=None)

    def update_fails(*_a, **_k):
        raise RuntimeError("db down")
    real_table = fake.table

    def table(name):
        q = real_table(name)
        if name == "subscriptions":
            q.update = update_fails
        return q
    monkeypatch.setattr(fake, "table", table)
    with pytest.raises(HTTPException) as e:
        await sub.cancel_subscription(_req(), sub.CancelRequest(reason="other", accept_offer=True))
    assert e.value.status_code == 500
    assert _offer_rows(fake) == []


async def test_old_offer_outside_cooldown_does_not_block_claim(retention):
    fake, credits = retention("active", events=[
        {"id": "old", "user_id": "u1", "outcome": "offer_accepted", "happened_at": _iso(-400)}])
    res = await sub.cancel_subscription(_req(), sub.CancelRequest(reason="not_using", accept_offer=True))
    assert res["outcome"] == "offer_accepted" and len(credits) == 1


@pytest.mark.parametrize("status,events,expected", [
    ("active", [], True),
    ("active", [{"id": "e", "user_id": "u1", "outcome": "offer_accepted", "happened_at": _iso(-10)}], False),
    ("trial", [], False),
    ("expired", [], False),
])
async def test_usage_summary_offer_available(retention, status, events, expected):
    retention(status, events=events)
    res = await sub.get_usage_summary(_req())
    assert res["offer_available"] is expected


# ─── Referral bonus ───────────────────────────────────────────

def _referral_db(monkeypatch, status, applied=0, signups=2):
    fake = FakeSupabase({
        "referrals": [{"code": "ABC", "referrer_user_id": "u1"}],
        "referral_signups": [{"id": f"rs{i}", "referrer_code": "ABC"} for i in range(signups)],
        "subscriptions": [{"user_id": "u1", "status": status, "bonus_months_applied": applied,
                           "bonus_active_until": None, "stripe_customer_id": "cus_1"}],
    })
    monkeypatch.setattr(sub, "supabase", fake)
    return fake


def test_referral_bonus_granted_once_even_when_reentered(monkeypatch):
    fake = _referral_db(monkeypatch, "active")
    credits = []

    def credit(cid, **k):
        credits.append(k["amount"])
        sub.maybe_grant_referral_bonus("u1")
    monkeypatch.setattr(sub.stripe.Customer, "create_balance_transaction", credit)
    state = sub.maybe_grant_referral_bonus("u1")
    assert credits == [-sub.PRICE_AMOUNT]
    assert state["newly_granted"] == 1
    assert fake.rows("subscriptions")[0]["bonus_months_applied"] == 1


def test_referral_bonus_trial_extends_window(monkeypatch):
    fake = _referral_db(monkeypatch, "trial", signups=4)
    state = sub.maybe_grant_referral_bonus("u1")
    row = fake.rows("subscriptions")[0]
    assert state["newly_granted"] == 2 and row["bonus_months_applied"] == 2
    assert row["bonus_active_until"] > _iso(59)
    assert sub.maybe_grant_referral_bonus("u1")["newly_granted"] == 0


def test_referral_bonus_not_granted_when_claim_lost(monkeypatch):
    fake = _referral_db(monkeypatch, "trial")
    real_table = fake.table

    def table(name):
        q = real_table(name)
        if name == "subscriptions":
            real_update = q.update

            def update(patch):
                if "bonus_months_applied" in patch:
                    fake.rows("subscriptions")[0]["bonus_months_applied"] = 1
                return real_update(patch)
            q.update = update
        return q
    monkeypatch.setattr(fake, "table", table)
    state = sub.maybe_grant_referral_bonus("u1")
    assert state["newly_granted"] == 0
    assert fake.rows("subscriptions")[0]["bonus_active_until"] is None


def test_referral_bonus_claim_rolled_back_when_grant_fails(monkeypatch):
    fake = _referral_db(monkeypatch, "trial")
    real_table = fake.table

    def table(name):
        q = real_table(name)
        if name == "subscriptions":
            real_update = q.update

            def update(patch):
                if "bonus_active_until" in patch:
                    raise RuntimeError("db down")
                return real_update(patch)
            q.update = update
        return q
    monkeypatch.setattr(fake, "table", table)
    state = sub.maybe_grant_referral_bonus("u1")
    assert state["newly_granted"] == 0
    assert fake.rows("subscriptions")[0]["bonus_months_applied"] == 0


async def test_delete_account_evicts_cached_tokens(deletion):
    from app.services import user_auth
    with user_auth._lock:
        user_auth._cache["k1"] = (time.time() + 60, "u1")
        user_auth._cache["k2"] = (time.time() + 60, "u2")
    await _delete()
    assert [uid for _, uid in user_auth._cache.values()] == ["u2"]
