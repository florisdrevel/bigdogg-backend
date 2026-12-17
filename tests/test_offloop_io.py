"""Blocking PDF, email and Stripe work runs in the threadpool; the logo
cache, cron single-run guard and per-user locks keep the old outcomes."""
import asyncio
import io
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from app.routers import invoices as invoices_router
from app.routers import payments as payments_router
from app.routers import pdf as pdf_router
from app.routers import profile as profile_router
from app.routers import reminders as reminders_router
from app.services import cron_auth, logo_cache
from tests.fake_supabase import FakeSupabase

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _req(headers=None):
    return SimpleNamespace(headers=headers or {}, client=SimpleNamespace(host="1.2.3.4"))


@pytest.fixture(autouse=True)
def _fresh_logo_cache():
    logo_cache.clear()
    yield
    logo_cache.clear()


class _Resp:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


@pytest.fixture
def fetches(monkeypatch):
    calls = []

    def urlopen(req, timeout=None):
        calls.append((req.full_url, timeout))
        return _Resp(PNG + str(len(calls)).encode())

    monkeypatch.setattr(logo_cache.urllib.request, "urlopen", urlopen)
    return calls


URL = "https://x.supabase.co/storage/v1/object/public/logos/user-A/logo.png"


# ── logo cache ─────────────────────────────────────────────────
def test_logo_fetched_once_within_ttl(fetches):
    a = logo_cache.fetch_logo_bytes(URL)
    b = logo_cache.fetch_logo_bytes(URL)
    assert a == b
    assert fetches == [(URL, 5)]


def test_logo_refetched_after_ttl(fetches, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(logo_cache.time, "monotonic", lambda: now[0])
    logo_cache.fetch_logo_bytes(URL)
    now[0] += logo_cache.LOGO_TTL_SECONDS + 1
    logo_cache.fetch_logo_bytes(URL)
    assert len(fetches) == 2


def test_forget_user_logos_drops_only_that_user(fetches):
    other = URL.replace("user-A", "user-B")
    logo_cache.fetch_logo_bytes(URL)
    logo_cache.fetch_logo_bytes(other)
    logo_cache.forget_user_logos("user-A")
    logo_cache.fetch_logo_bytes(URL)
    logo_cache.fetch_logo_bytes(other)
    assert [u for u, _ in fetches] == [URL, other, URL]


def test_fetch_racing_an_upload_does_not_store_old_bytes(monkeypatch):
    def urlopen(req, timeout=None):
        logo_cache.forget_user_logos("user-A")
        return _Resp(b"old")

    monkeypatch.setattr(logo_cache.urllib.request, "urlopen", urlopen)
    assert logo_cache.fetch_logo_bytes(URL) == b"old"
    assert URL not in logo_cache._cache


def test_failed_fetch_is_not_cached(monkeypatch, fetches):
    def boom(*_a, **_k):
        raise OSError("timeout")

    good = logo_cache.urllib.request.urlopen
    monkeypatch.setattr(logo_cache.urllib.request, "urlopen", boom)
    with pytest.raises(OSError):
        logo_cache.fetch_logo_bytes(URL)
    monkeypatch.setattr(logo_cache.urllib.request, "urlopen", good)
    assert logo_cache.fetch_logo_bytes(URL).startswith(PNG)


def test_cache_is_bounded(fetches, monkeypatch):
    monkeypatch.setattr(logo_cache, "_MAX_ENTRIES", 3)
    for i in range(5):
        logo_cache.fetch_logo_bytes(f"{URL}?{i}")
    assert len(logo_cache._cache) == 3
    assert logo_cache._total_bytes == sum(len(v[1]) for v in logo_cache._cache.values())


def test_invoice_pdf_uses_cached_logo(fetches):
    profile = {"logo_url": URL, "business_name": "Acme"}
    invoice = {"invoice_number": "F-1", "invoice_date": "2026-01-01", "due_date": "2026-01-15",
               "subtotal_ex_btw": 10, "btw_amount": 2.1, "total_incl_btw": 12.1}
    client = {"contact_name": "C", "email": "c@x.nl", "company_name": ""}
    first = pdf_router._generate_pdf(invoice, [], profile, client)
    second = pdf_router._generate_pdf(invoice, [], profile, client)
    assert first[:5] == b"%PDF-" and second[:5] == b"%PDF-"
    assert len(fetches) == 1


# ── logo upload/remove invalidate ──────────────────────────────
class _Storage:
    def from_(self, _bucket):
        return self

    def create_bucket(self, *_a, **_k):
        raise Exception("exists")

    def remove(self, *_a, **_k):
        return None

    def upload(self, *_a, **_k):
        return None

    def get_public_url(self, path):
        return f"https://x.supabase.co/storage/v1/object/public/logos/{path}"


@pytest.fixture
def logo_env(monkeypatch):
    fake = FakeSupabase({"user_profiles": [{"id": "user-A"}]})
    fake.storage = _Storage()
    fake.auth = SimpleNamespace(get_user=lambda _t: SimpleNamespace(user=SimpleNamespace(id="user-A")))
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "_logo_bucket_checked", False)
    monkeypatch.setattr(profile_router, "get_user_id", lambda _r: "user-A")


async def test_logo_upload_invalidates_cache(logo_env, fetches):
    logo_cache.fetch_logo_bytes(URL)
    await profile_router.upload_logo(_req({"authorization": "Bearer t"}),
                                     UploadFile(file=io.BytesIO(PNG), filename="logo.png"))
    logo_cache.fetch_logo_bytes(URL)
    assert len(fetches) == 2


async def test_logo_remove_invalidates_cache(logo_env, fetches):
    logo_cache.fetch_logo_bytes(URL)
    await profile_router.remove_logo(_req())
    assert URL not in logo_cache._cache


# ── routes hand PDF builds to a worker thread ──────────────────
async def test_invoice_pdf_route_renders_off_loop(monkeypatch):
    fake = FakeSupabase({
        "invoices": [{"id": "inv-1", "user_id": "user-A", "invoice_number": "F-1"}],
        "invoice_lines": [],
        "user_profiles": [{"id": "user-A"}],
    })
    monkeypatch.setattr(pdf_router, "supabase", fake)
    monkeypatch.setattr(pdf_router, "resolve_download_identity", lambda *_a, **_k: ("user-A", "a@b.nl"))
    seen = {}

    def render(invoice, lines, profile, client, sender_email):
        seen["thread"] = threading.get_ident()
        seen["sender"] = sender_email
        return b"%PDF-stub"

    monkeypatch.setattr(pdf_router, "_generate_pdf", render)
    resp = await pdf_router.generate_invoice_pdf("inv-1", _req(), token=None)
    assert resp.body == b"%PDF-stub"
    assert seen["thread"] != threading.get_ident()
    assert seen["sender"] == "a@b.nl"


# ── manual reminder: parallel taps still count 1, 2 ────────────
async def test_parallel_reminders_keep_counting(monkeypatch):
    fake = FakeSupabase({
        "invoices": [{"id": "inv-1", "user_id": "user-A", "invoice_number": "F-1",
                      "total_incl_btw": 10, "due_date": "2026-01-01", "reminder_count": 0,
                      "client_email": "c@x.nl", "client_name": "C"}],
        "user_profiles": [{"id": "user-A"}],
    })
    monkeypatch.setattr(invoices_router, "supabase", fake)
    monkeypatch.setattr(invoices_router, "get_user_id", lambda _r: "user-A")
    monkeypatch.setattr(invoices_router, "require_active_access", lambda _u: None)
    monkeypatch.setattr(invoices_router.settings, "resend_api_key", "re_test")
    sent = []

    def slow_send(payload):
        time.sleep(0.05)
        sent.append(payload["to"])

    monkeypatch.setattr(invoices_router.resend.Emails, "send", slow_send)
    results = await asyncio.gather(
        invoices_router.send_reminder("inv-1", _req()),
        invoices_router.send_reminder("inv-1", _req()),
    )
    assert sorted(r["reminder_count"] for r in results) == [1, 2]
    assert fake.rows("invoices")[0]["reminder_count"] == 2
    assert len(sent) == 2


# ── payment link: a double tap creates one Stripe link ─────────
async def test_parallel_payment_link_requests_create_one_link(monkeypatch):
    fake = FakeSupabase({
        "invoices": [{"id": "inv-1", "user_id": "user-A", "invoice_number": "F-1",
                      "total_incl_btw": 12.1, "payment_link": None}],
        "user_profiles": [{"id": "user-A", "stripe_connect_account_id": "acct_1",
                           "stripe_connect_enabled": True, "business_name": "Acme"}],
    })
    monkeypatch.setattr(payments_router, "supabase", fake)
    monkeypatch.setattr(payments_router, "get_user_id", lambda _r: "user-A")
    created = []

    def slow(kind):
        def make(**_k):
            time.sleep(0.03)
            created.append(kind)
            return SimpleNamespace(id=f"{kind}_{len(created)}", url=f"https://pay/{len(created)}")
        return make

    monkeypatch.setattr(payments_router.stripe.Product, "create", slow("prod"))
    monkeypatch.setattr(payments_router.stripe.Price, "create", slow("price"))
    monkeypatch.setattr(payments_router.stripe.PaymentLink, "create", slow("plink"))
    a, b = await asyncio.gather(
        payments_router.create_payment_link("inv-1", _req()),
        payments_router.create_payment_link("inv-1", _req()),
    )
    assert created == ["prod", "price", "plink"]
    assert a == b


# ── cron single-run guard ──────────────────────────────────────
async def test_cron_rejects_bad_secret_before_running(monkeypatch):
    monkeypatch.setattr(reminders_router, "supabase", None)
    with pytest.raises(HTTPException) as exc:
        await reminders_router.payment_reminders_cron(_req({"x-cron-secret": "wrong"}))
    assert exc.value.status_code == 401


async def test_overlapping_cron_runs_are_serialized():
    active = {"now": 0, "max": 0}

    @cron_auth.single_run("test-job")
    async def job(request):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.02)
        active["now"] -= 1
        return "ok"

    req = _req({"x-cron-secret": "fake_cron_secret_for_tests"})
    assert await asyncio.gather(job(req), job(req), job(req)) == ["ok"] * 3
    assert active["max"] == 1
