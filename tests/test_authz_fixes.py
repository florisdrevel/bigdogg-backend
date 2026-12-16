"""Authorization hardening: receipts, quote/invoice/product-group ids,
invoice status, accountant hours, FCM tokens, the Stripe Connect webhook,
the TrueLayer link state and batched bank-link lookups."""
import itertools
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import accountants as acc
from app.routers import banking
from app.routers import devices as devices_router
from app.routers import expenses as expenses_router
from app.routers import investments as investments_router
from app.routers import invoices as invoices_router
from app.routers import payments as payments_router
from app.routers import product_groups as groups_router
from app.routers import quotes as quotes_router
from app.routers import reports as reports_router
from app.services import invoice_paid, receipts, tenant_db
from tests.fake_supabase import FakeSupabase


class _IdFake(FakeSupabase):
    _ids = itertools.count(1)

    def table(self, name):
        q = super().table(name)
        insert = q.insert

        def _insert(data):
            rows = data if isinstance(data, list) else [data]
            for r in rows:
                r.setdefault("id", f"{name}-{next(self._ids)}")
            return insert(data)

        q.insert = _insert
        return q


def _req(body=None):
    async def _json():
        return body or {}
    return SimpleNamespace(json=_json, headers={"content-length": "1"})


def _tables():
    return {
        "projects": [
            {"id": "proj-A", "user_id": "user-A", "name": "Site A"},
            {"id": "proj-B", "user_id": "user-B", "name": "Site B"},
        ],
        "products": [
            {"id": "prod-A", "user_id": "user-A", "name": "Uur", "unit": "hour"},
            {"id": "prod-B", "user_id": "user-B", "name": "Dag", "unit": "day"},
        ],
        "clients": [{"id": "cli-A", "user_id": "user-A", "contact_name": "C", "email": "c@x.nl", "company_name": "Co"}],
        "quotes": [{"id": "q-A", "user_id": "user-A", "status": "draft", "project_id": None}],
        "quote_lines": [],
        "invoices": [
            {"id": "inv-A", "user_id": "user-A", "status": "sent"},
            {"id": "inv-B", "user_id": "user-B", "status": "sent"},
        ],
        "invoice_lines": [],
        "product_groups": [{"id": "g-A", "user_id": "user-A", "name": "G", "is_active": True}],
        "product_group_items": [],
        "user_profiles": [
            {"id": "user-A", "stripe_connect_account_id": "acct_A"},
            {"id": "user-B", "stripe_connect_account_id": "acct_B"},
        ],
        "fcm_device_tokens": [],
        "bank_transaction_links": [],
    }


@pytest.fixture
def db(monkeypatch):
    fake = _IdFake(_tables())
    for mod in (quotes_router, invoices_router, groups_router, tenant_db, receipts,
                devices_router, payments_router, invoice_paid, banking, acc,
                expenses_router, investments_router, reports_router):
        monkeypatch.setattr(mod, "supabase", fake)
    monkeypatch.setattr(invoices_router, "require_active_access", lambda _uid: "paid")
    monkeypatch.setattr(invoices_router, "schedule_reconcile", lambda _uid: None)
    monkeypatch.setattr(invoices_router, "generate_invoice_number", lambda _uid: "2026-0001")
    monkeypatch.setattr(investments_router, "schedule_reconcile", lambda _uid: None)
    monkeypatch.setattr(quotes_router, "generate_quote_number", lambda _uid: "OFFERTE-2026-000001")
    monkeypatch.setattr(invoice_paid, "notify_invoice_paid", lambda _iid: None)
    monkeypatch.setattr(payments_router, "notify_invoice_paid", lambda _iid: None)
    return fake


def _as(monkeypatch, uid, *mods):
    for mod in mods:
        monkeypatch.setattr(mod, "get_user_id", lambda _req, _uid=uid: _uid)


# ── receipts ────────────────────────────────────────────────────

@pytest.mark.parametrize("value,owner,signed", [
    ("user-A/e-1.jpg", "user-A", True),
    ("https://x.supabase.co/storage/v1/object/public/receipts/user-A/e-1.jpg", "user-A", True),
    ("user-B/e-9.jpg", "user-A", False),
    ("https://x.supabase.co/storage/v1/object/public/receipts/user-B/e-9.jpg", "user-A", False),
    ("user-A/../user-B/e-9.jpg", "user-A", False),
    ("user-A/e-1.jpg", "", False),
    ("https://example.com/no-bucket.jpg", "user-A", False),
    ("", "user-A", False),
])
def test_signed_receipt_url_only_signs_owner_paths(db, value, owner, signed):
    assert bool(receipts.signed_receipt_url(value, owner)) is signed


async def test_investment_create_ignores_receipt_url_from_body(db, monkeypatch):
    _as(monkeypatch, "user-A", investments_router)
    res = await investments_router.add_investment(_req({
        "amount": 900, "description": "Desk", "receipt_url": "user-B/e-9.jpg",
    }))
    assert res["success"] is True
    assert "receipt_url" not in db.rows("investments")[0]


async def test_investment_list_does_not_sign_foreign_receipt(db, monkeypatch):
    db.rows("investments").append({"id": "i-A", "user_id": "user-A", "amount": 900,
                                   "purchase_date": "2026-01-01", "receipt_url": "user-B/e-9.jpg"})
    _as(monkeypatch, "user-A", investments_router)
    res = await investments_router.get_investments(_req())
    assert res["investments"][0]["receipt_url"] == "user-B/e-9.jpg"


async def test_expense_list_signs_own_receipt(db, monkeypatch):
    db.rows("expenses").append({"id": "e-1", "user_id": "user-A", "expense_date": "2026-01-01",
                                "receipt_url": "user-A/e-1.jpg"})
    _as(monkeypatch, "user-A", expenses_router)
    res = await expenses_router.get_expenses(_req())
    assert res["expenses"][0]["receipt_url"].startswith("http://fake/user-A/e-1.jpg")


# ── quotes / invoices / product groups ─────────────────────────

def _quote_line(product_id):
    return quotes_router.QuoteLine(description="Werk", quantity=1, unit_price_ex_btw=10, product_id=product_id)


async def test_quote_create_foreign_project_404s(db, monkeypatch):
    _as(monkeypatch, "user-A", quotes_router)
    body = quotes_router.QuoteCreate(client_id="cli-A", lines=[_quote_line(None)], project_id="proj-B")
    with pytest.raises(HTTPException) as exc:
        await quotes_router.create_quote(body, _req())
    assert exc.value.status_code == 404
    assert len(db.rows("quotes")) == 1


async def test_quote_create_keeps_own_ids_and_drops_foreign_product(db, monkeypatch):
    _as(monkeypatch, "user-A", quotes_router)
    body = quotes_router.QuoteCreate(client_id="cli-A", project_id="proj-A",
                                     lines=[_quote_line("prod-A"), _quote_line("prod-B")])
    await quotes_router.create_quote(body, _req())
    assert db.rows("quotes")[-1]["project_id"] == "proj-A"
    assert [l.get("product_id") for l in db.rows("quote_lines")] == ["prod-A", None]


async def test_quote_create_empty_project_is_none(db, monkeypatch):
    _as(monkeypatch, "user-A", quotes_router)
    body = quotes_router.QuoteCreate(client_id="cli-A", project_id="", lines=[_quote_line(None)])
    await quotes_router.create_quote(body, _req())
    assert db.rows("quotes")[-1]["project_id"] is None


async def test_quote_update_project_and_lines(db, monkeypatch):
    _as(monkeypatch, "user-A", quotes_router)
    with pytest.raises(HTTPException) as exc:
        await quotes_router.update_quote("q-A", quotes_router.QuoteUpdate(project_id="proj-B"), _req())
    assert exc.value.status_code == 404
    await quotes_router.update_quote("q-A", quotes_router.QuoteUpdate(
        project_id="proj-A", lines=[_quote_line("prod-B"), _quote_line("prod-A")]), _req())
    assert db.rows("quotes")[0]["project_id"] == "proj-A"
    assert [l.get("product_id") for l in db.rows("quote_lines")] == [None, "prod-A"]
    await quotes_router.update_quote("q-A", quotes_router.QuoteUpdate(project_id=""), _req())
    assert db.rows("quotes")[0]["project_id"] is None


async def test_invoice_create_drops_foreign_product_id(db, monkeypatch):
    _as(monkeypatch, "user-A", invoices_router)
    line = lambda pid: invoices_router.InvoiceLine(description="Werk", quantity=1, unit_price_ex_btw=10, product_id=pid)
    body = invoices_router.InvoiceCreate(client_id="cli-A", lines=[line("prod-A"), line("prod-B"), line(None)])
    res = await invoices_router.create_invoice(body, _req())
    assert res["invoice_number"] == "2026-0001"
    assert [l.get("product_id") for l in db.rows("invoice_lines")] == ["prod-A", None, None]


async def test_product_group_items_keep_only_own_products(db, monkeypatch):
    _as(monkeypatch, "user-A", groups_router)
    items = [groups_router.GroupItemIn(product_id="prod-A"), groups_router.GroupItemIn(product_id="prod-B")]
    await groups_router.update_group("g-A", groups_router.GroupUpdate(items=items), _req())
    assert [i["product_id"] for i in db.rows("product_group_items")] == ["prod-A"]
    await groups_router.create_group(groups_router.GroupCreate(name="N", items=items), _req())
    assert [i["product_id"] for i in db.rows("product_group_items")] == ["prod-A", "prod-A"]


# ── invoice status ─────────────────────────────────────────────

@pytest.mark.parametrize("status", ["draft", "sent", "overdue", "paid"])
async def test_invoice_status_accepts_known_values(db, monkeypatch, status):
    _as(monkeypatch, "user-A", invoices_router)
    await invoices_router.update_status("inv-A", _req({"status": status}))
    assert db.rows("invoices")[0]["status"] == status


@pytest.mark.parametrize("status", [None, ""])
async def test_invoice_status_empty_is_a_noop(db, monkeypatch, status):
    _as(monkeypatch, "user-A", invoices_router)
    res = await invoices_router.update_status("inv-A", _req({"status": status}))
    assert res == {"message": "Status updated"}
    assert db.rows("invoices")[0]["status"] == "sent"
    res = await invoices_router.update_invoice("inv-A", _req({"status": status, "notes": "n"}))
    assert res == {"success": True}
    assert db.rows("invoices")[0]["status"] == "sent"
    assert db.rows("invoices")[0]["notes"] == "n"


@pytest.mark.parametrize("status", ["cancelled", "PAID", 3])
async def test_invoice_status_rejects_unknown_values(db, monkeypatch, status):
    _as(monkeypatch, "user-A", invoices_router)
    for call in (invoices_router.update_status, invoices_router.update_invoice):
        with pytest.raises(HTTPException) as exc:
            await call("inv-A", _req({"status": status}))
        assert exc.value.status_code == 400
    assert db.rows("invoices")[0]["status"] == "sent"


# ── accountant hours ───────────────────────────────────────────

async def test_portal_hours_project_names_scoped_to_owner(db, monkeypatch):
    db.rows("hours").extend([
        {"id": "h1", "user_id": "user-A", "hours": 2, "date": "2026-03-01", "project_id": "proj-A"},
        {"id": "h2", "user_id": "user-A", "hours": 1, "date": "2026-03-02", "project_id": "proj-B"},
    ])
    monkeypatch.setattr(acc, "_resolve_portal_token", lambda _t, _r: {"user_id": "user-A"})
    monkeypatch.setattr(acc, "_invoice_derived_hours", lambda *_a: (0.0, []))
    res = await acc.portal_hours("tok", _req(), 2026)
    text = repr(res)
    assert "Site A" in text
    assert "Site B" not in text


# ── FCM tokens ─────────────────────────────────────────────────

async def test_fcm_register_moves_token_to_current_user(db, monkeypatch):
    db.rows("fcm_device_tokens").extend([
        {"user_id": "user-B", "fcm_token": "tok-1", "platform": "android"},
        {"user_id": "user-B", "fcm_token": "tok-2", "platform": "android"},
    ])
    _as(monkeypatch, "user-A", devices_router)
    await devices_router.register_fcm_token(_req({"token": "tok-1", "platform": "android"}))
    owners = sorted((r["user_id"], r["fcm_token"]) for r in db.rows("fcm_device_tokens"))
    assert owners == [("user-A", "tok-1"), ("user-B", "tok-2")]


# ── Stripe Connect webhook ─────────────────────────────────────

def _connect_event(account, invoice_id, event_type="checkout.session.completed"):
    payload = {"id": f"evt_{invoice_id}_{account}", "type": event_type,
               "data": {"object": {"metadata": {"invoice_id": invoice_id}, "payment_status": "paid"}}}
    if account is not None:
        payload["account"] = account
    return payments_router.stripe.Event.construct_from(payload, "sk_test")


@pytest.fixture
def connect(db, monkeypatch):
    monkeypatch.setattr(payments_router.settings, "stripe_connect_webhook_secret", "whsec_test")
    monkeypatch.setattr(payments_router, "_claim_event", lambda *_a: True)
    holder = {}
    monkeypatch.setattr(payments_router.stripe.Webhook, "construct_event",
                        lambda *_a: holder["event"])

    async def _body():
        return b"{}"

    async def send(event):
        holder["event"] = event
        return await payments_router.connect_webhook(
            SimpleNamespace(body=_body, headers={"stripe-signature": "sig"}))
    return send


@pytest.mark.parametrize("event_type", ["checkout.session.completed", "payment_intent.succeeded", "charge.succeeded"])
async def test_connect_webhook_marks_own_invoice_paid(db, connect, event_type):
    res = await connect(_connect_event("acct_A", "inv-A", event_type))
    assert res == {"status": "ok"}
    assert db.rows("invoices")[0]["status"] == "paid"


@pytest.mark.parametrize("account", ["acct_B", None, "acct_unknown"])
async def test_connect_webhook_skips_invoice_of_other_account(db, connect, account):
    res = await connect(_connect_event(account, "inv-A"))
    assert res == {"status": "ok"}
    assert db.rows("invoices")[0]["status"] == "sent"


async def test_connect_webhook_unknown_invoice_is_ignored(db, connect):
    res = await connect(_connect_event("acct_A", "inv-missing"))
    assert res == {"status": "ok"}


# ── TrueLayer link state ───────────────────────────────────────

@pytest.fixture
def tl(db, monkeypatch):
    monkeypatch.setattr(banking, "_live_enabled", lambda _uid: True)
    monkeypatch.setattr(banking, "_ensure_credentials_configured", lambda: None)
    monkeypatch.setattr(banking, "_build_auth_url", lambda state: f"https://auth/?state={state}")

    async def _exchange(_code):
        raise HTTPException(status_code=400, detail="stop here")
    monkeypatch.setattr(banking, "_exchange_code", _exchange)
    return db


async def test_connect_state_carries_issue_time(tl, monkeypatch):
    _as(monkeypatch, "user-A", banking)
    before = int(time.time())
    await banking.connect_bank(_req())
    state = tl.rows("user_profiles")[0]["tl_link_state"]
    token, _, issued = state.rpartition(".")
    assert len(token) >= 32
    assert before <= int(issued) <= int(time.time())


@pytest.mark.parametrize("state,expected", [
    (f"abc.{int(time.time())}", "token_exchange_failed"),
    (f"abc.{int(time.time()) - 31 * 60}", "state_expired"),
    ("legacystatewithoutdot", "token_exchange_failed"),
    ("abc.notanumber", "state_expired"),
])
async def test_callback_state_ttl(tl, state, expected):
    tl.rows("user_profiles")[0]["tl_link_state"] = state
    res = await banking.banking_callback(code="c", state=state, error=None, error_description=None)
    assert res.headers["location"].endswith(expected)
    assert tl.rows("user_profiles")[0]["tl_link_state"] is None


async def test_callback_state_is_single_use(tl):
    tl.rows("user_profiles")[0]["tl_link_state"] = "legacystate"
    await banking.banking_callback(code="c", state="legacystate", error=None, error_description=None)
    res = await banking.banking_callback(code="c", state="legacystate", error=None, error_description=None)
    assert res.headers["location"].endswith("invalid_state")


# ── batched link lookups ───────────────────────────────────────

def test_existing_links_are_fetched_in_batches(db, monkeypatch):
    tx_ids = [f"tx-{i}" for i in range(250)]
    db.rows("bank_transaction_links").extend(
        {"user_id": "user-A", "tx_id": t, "link_type": "expense", "linked_id": f"e-{t}", "auto": True}
        for t in tx_ids
    )
    db.rows("bank_transaction_links").append(
        {"user_id": "user-B", "tx_id": "tx-1", "link_type": "expense", "linked_id": "x", "auto": True})
    sizes = []
    real_table = db.table

    def _table(name):
        q = real_table(name)
        real_in = q.in_

        def _in(col, values):
            sizes.append(len(values))
            return real_in(col, values)
        q.in_ = _in
        return q

    monkeypatch.setattr(db, "table", _table)
    links = banking._existing_links_for("user-A", tx_ids)
    assert sizes == [100, 100, 50]
    assert set(links) == set(tx_ids)
    assert links["tx-1"]["linked_id"] == "e-tx-1"


async def test_enriched_transactions_keep_links_beyond_first_batch(db, monkeypatch):
    rows = [{"external_id": f"tx-{i}", "user_id": "user-A", "date": "2026-01-01", "amount": -1.0,
             "description": "x"} for i in range(150)]
    db.rows("bank_transactions").extend(rows)
    db.rows("bank_transaction_links").append(
        {"user_id": "user-A", "tx_id": "tx-149", "link_type": "ignored", "linked_id": None, "auto": False})
    enriched, _ = await banking._enriched_transactions_for_user("user-A", 500)
    tx = next(t for t in enriched if t["id"] == "tx-149")
    assert (tx.get("link") or {}).get("type") == "ignored"
