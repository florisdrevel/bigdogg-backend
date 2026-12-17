"""Security headers, gzip, debug route gating, email escaping, CSV formula
guarding, per-user send limits, upload caps and PDF markup escaping."""
import csv
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.testclient import TestClient

from app import main
from app.routers import accountants as acc
from app.routers import auth as auth_router
from app.routers import email as email_router
from app.routers import invoices as invoices_router
from app.routers import pdf as pdf_router
from app.routers import profile as profile_router
from app.routers import quotes as quotes_router
from app.routers import support as support_router
from app.services import uploads
from app.services.rate_limit import SlidingWindowLimiter
from tests.fake_supabase import FakeSupabase


def _req(headers=None, ip="1.2.3.4"):
    return SimpleNamespace(headers=headers or {}, client=SimpleNamespace(host=ip))


def _upload(data: bytes, filename: str, size=None) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename, size=size)


class _Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"database used: {name}")


# ── main.py: headers, gzip, /debug-headers ─────────────────────
@pytest.fixture
def client():
    return TestClient(main.app)


def test_api_responses_carry_security_headers(client):
    r = client.get("/api/v1/invoices/")
    assert r.status_code == 401
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["strict-transport-security"] == "max-age=31536000"


def test_non_api_responses_untouched(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert "x-frame-options" not in r.headers


def test_gzip_middleware_installed_with_1kb_threshold():
    gz = [m for m in main.app.user_middleware if m.cls is GZipMiddleware]
    assert gz and gz[0].kwargs["minimum_size"] == 1024


def test_large_static_response_is_gzipped(client):
    r = client.get("/flutter_bootstrap.js", headers={"Accept-Encoding": "gzip"})
    if r.status_code != 200:
        pytest.skip("static build not present")
    assert r.headers.get("content-encoding") == "gzip"


def test_small_response_not_gzipped(client):
    r = client.get("/health", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in r.headers


def test_debug_headers_requires_cron_secret(client):
    assert client.get("/debug-headers").status_code == 401
    r = client.get("/debug-headers", headers={"x-cron-secret": "fake_cron_secret_for_tests"})
    assert r.status_code == 200
    assert "headers" in r.json()


# ── new-device + portal emails escape request-derived text ─────
def test_new_device_email_escapes_ip_and_location(monkeypatch):
    sent = []
    monkeypatch.setattr(auth_router.resend.Emails, "send", lambda payload: sent.append(payload))
    monkeypatch.setattr(auth_router, "_ip_location", lambda ip: "<b>Evil</b> & Co")
    auth_router._send_new_device_email("a@b.c", "Mozilla", "<script>x</script>")
    html_body = sent[0]["html"]
    assert "<script>" not in html_body
    assert "&lt;script&gt;x&lt;/script&gt;" in html_body
    assert "&lt;b&gt;Evil&lt;/b&gt; &amp; Co" in html_body


def test_ip_location_skips_non_ip_values(monkeypatch):
    def _boom(*_a, **_kw):
        raise AssertionError("network used")
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    assert auth_router._ip_location("1.2.3.4/../../admin") == ""
    assert auth_router._ip_location("not-an-ip") == ""


def test_portal_first_access_email_escapes_ip(monkeypatch):
    sent = []
    fake = SimpleNamespace(auth=SimpleNamespace(admin=SimpleNamespace(
        get_user_by_id=lambda _id: SimpleNamespace(user=SimpleNamespace(email="o@b.c")))))
    monkeypatch.setattr(acc, "supabase", fake)
    monkeypatch.setattr(acc.resend.Emails, "send", lambda payload: sent.append(payload))
    acc._send_first_access_email("owner-1", "<img src=x onerror=alert(1)>")
    assert "<img" not in sent[0]["html"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in sent[0]["html"]


# ── accountant CSV export ──────────────────────────────────────
@pytest.mark.parametrize("value,expected", [
    ("=HYPERLINK(\"http://x\")", "'=HYPERLINK(\"http://x\")"),
    ("+31 6 1234", "'+31 6 1234"),
    ("-5 korting", "'-5 korting"),
    ("@SUM(A1)", "'@SUM(A1)"),
    ("\tcmd", "'\tcmd"),
    ("\rcmd", "'\rcmd"),
    ("Webdesign", "Webdesign"),
    ("2026-001", "2026-001"),
    ("", ""),
])
def test_csv_safe(value, expected):
    assert acc._csv_safe(value) == expected


async def test_portal_export_guards_text_columns_only(monkeypatch):
    tables = {
        "accountant_invites": [{
            "token": "tok", "user_id": "owner-1", "email": "a@b.c", "used": False,
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),
        }],
        "invoices": [{
            "id": "inv-1", "user_id": "owner-1", "invoice_number": "=1+1",
            "invoice_date": "2026-03-01", "status": "sent",
            "client_name": "@evil", "client_company": None,
        }],
        "invoice_lines": [{
            "invoice_id": "inv-1", "description": "=cmd|' /C calc'!A0",
            "quantity": 1, "unit_price_ex_btw": -10, "btw_rate": 21,
            "line_total_ex_btw": -10,
        }],
        "expenses": [{
            "user_id": "owner-1", "expense_date": "2026-03-02", "description": "+SUM(1)",
            "amount_ex_btw": 5, "btw_amount": 1.05, "btw_rate": 21, "category": "office",
        }],
    }
    monkeypatch.setattr(acc, "supabase", FakeSupabase(tables))
    monkeypatch.setattr(acc, "_log_portal_access", lambda *a, **kw: None)
    resp = await acc.portal_export_csv("tok", _req(), year=2026)
    rows = list(csv.reader(io.StringIO(resp.body.decode()), delimiter=";"))
    sale = next(r for r in rows if r[0] == "Verkoop")
    cost = next(r for r in rows if r[0] == "Inkoop")
    assert sale[2] == "'=1+1"
    assert sale[3] == "'@evil"
    assert sale[4].startswith("'=cmd")
    assert sale[5] == "-10,00"
    assert cost[4] == "'+SUM(1)"


# ── per-user send limits ───────────────────────────────────────
def test_send_limiters_configured():
    assert (acc._invite_limiter.max_hits, acc._invite_limiter.window) == (10, 3600)
    assert (email_router._send_limiter.max_hits, email_router._send_limiter.window) == (60, 3600)
    assert (invoices_router._reminder_limiter.max_hits, invoices_router._reminder_limiter.window) == (60, 3600)
    assert (support_router._support_global_limiter.max_hits,
            support_router._support_global_limiter.window) == (50, 3600)


def _exhausted(limiter, key):
    fresh = SlidingWindowLimiter(max_hits=1, window_seconds=limiter.window, detail=limiter.detail)
    fresh.check(key)
    return fresh


async def test_invite_limited_per_user(monkeypatch):
    monkeypatch.setattr(acc, "get_user_id", lambda _r: "user-A")
    monkeypatch.setattr(acc, "_invite_limiter", _exhausted(acc._invite_limiter, "invite:user-A"))
    monkeypatch.setattr(acc, "supabase", _Untouchable())
    with pytest.raises(HTTPException) as exc:
        await acc.invite_accountant(_req())
    assert exc.value.status_code == 429
    assert "uitnodigingen" in exc.value.detail
    assert "Retry-After" in exc.value.headers


async def test_invoice_and_quote_email_share_limit(monkeypatch):
    monkeypatch.setattr(email_router, "get_user_id_and_email", lambda _r: ("user-A", "a@b.c"))
    monkeypatch.setattr(email_router, "_send_limiter", _exhausted(email_router._send_limiter, "email:user-A"))
    monkeypatch.setattr(email_router, "supabase", _Untouchable())
    for send, target in ((email_router.send_invoice_email, "inv-1"),
                         (email_router.send_quote_email, "q-1")):
        with pytest.raises(HTTPException) as exc:
            await send(target, _req())
        assert exc.value.status_code == 429
        assert "e-mails per uur" in exc.value.detail


async def test_email_limit_is_per_user(monkeypatch):
    lim = SlidingWindowLimiter(max_hits=1, window_seconds=3600)
    monkeypatch.setattr(email_router, "_send_limiter", lim)
    lim.check("email:user-B")
    monkeypatch.setattr(email_router, "get_user_id_and_email", lambda _r: ("user-A", "a@b.c"))
    monkeypatch.setattr(email_router, "supabase", FakeSupabase({"invoices": []}))
    with pytest.raises(HTTPException) as exc:
        await email_router.send_invoice_email("missing", _req())
    assert exc.value.status_code != 429


async def test_manual_reminder_limited(monkeypatch):
    monkeypatch.setattr(invoices_router, "get_user_id", lambda _r: "user-A")
    monkeypatch.setattr(invoices_router, "require_active_access", lambda _u: None)
    monkeypatch.setattr(invoices_router, "_reminder_limiter", _exhausted(invoices_router._reminder_limiter, "reminder:user-A"))
    monkeypatch.setattr(invoices_router, "supabase", _Untouchable())
    with pytest.raises(HTTPException) as exc:
        await invoices_router.send_reminder("inv-1", _req())
    assert exc.value.status_code == 429
    assert "herinneringen" in exc.value.detail


# ── support ────────────────────────────────────────────────────
_SUPPORT_BODY = {"name": "A", "email": "a@b.com", "message": "hi"}


async def test_support_response_hides_recipients(monkeypatch):
    monkeypatch.setattr(support_router, "_support_limiter", SlidingWindowLimiter(5, 600))
    monkeypatch.setattr(support_router, "_support_global_limiter", SlidingWindowLimiter(50, 3600))
    monkeypatch.setattr(support_router.resend.Emails, "send", lambda *_a, **_kw: {"id": "x"})
    assert await support_router.submit_support(_req(), dict(_SUPPORT_BODY)) == {"success": True}


async def test_support_error_hides_exception_text(monkeypatch):
    monkeypatch.setattr(support_router, "_support_limiter", SlidingWindowLimiter(5, 600))
    monkeypatch.setattr(support_router, "_support_global_limiter", SlidingWindowLimiter(50, 3600))

    def _fail(*_a, **_kw):
        raise RuntimeError("resend key re_secret123 invalid for info@bigdogg.nl")
    monkeypatch.setattr(support_router.resend.Emails, "send", _fail)
    with pytest.raises(HTTPException) as exc:
        await support_router.submit_support(_req(), dict(_SUPPORT_BODY))
    assert exc.value.status_code == 500
    assert "re_secret123" not in exc.value.detail
    assert "bigdogg.nl" not in exc.value.detail


async def test_support_global_cap_applies_across_ips(monkeypatch):
    monkeypatch.setattr(support_router, "_support_limiter", SlidingWindowLimiter(5, 600))
    monkeypatch.setattr(support_router, "_support_global_limiter",
                        SlidingWindowLimiter(1, 3600, detail=support_router._support_global_limiter.detail))
    monkeypatch.setattr(support_router.resend.Emails, "send", lambda *_a, **_kw: {"id": "x"})
    await support_router.submit_support(_req(ip="1.1.1.1"), dict(_SUPPORT_BODY))
    with pytest.raises(HTTPException) as exc:
        await support_router.submit_support(_req(ip="2.2.2.2"), dict(_SUPPORT_BODY))
    assert exc.value.status_code == 429


async def test_support_invalid_input_does_not_consume_global_cap(monkeypatch):
    monkeypatch.setattr(support_router, "_support_limiter", SlidingWindowLimiter(5, 600))
    monkeypatch.setattr(support_router, "_support_global_limiter", SlidingWindowLimiter(1, 3600))
    monkeypatch.setattr(support_router.resend.Emails, "send", lambda *_a, **_kw: {"id": "x"})
    with pytest.raises(HTTPException):
        await support_router.submit_support(_req(ip="1.1.1.1"), {"name": "", "email": "", "message": ""})
    assert (await support_router.submit_support(_req(ip="2.2.2.2"), dict(_SUPPORT_BODY)))["success"]


# ── uploads ────────────────────────────────────────────────────
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 32
GIF = b"GIF89a" + b"\0" * 32
WEBP = b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 32


async def test_read_capped_returns_full_content_under_limit():
    data = b"x" * (3 * 1024 * 1024 + 17)
    assert await uploads.read_capped(_upload(data, "a.pdf"), 4 * 1024 * 1024) == data


async def test_read_capped_413_when_streamed_size_exceeds():
    with pytest.raises(HTTPException) as exc:
        await uploads.read_capped(_upload(b"x" * 2049, "a.pdf"), 2048)
    assert exc.value.status_code == 413


async def test_read_capped_413_from_declared_size():
    with pytest.raises(HTTPException) as exc:
        await uploads.read_capped(_upload(b"x", "a.pdf", size=10 * 1024 * 1024), 1024)
    assert exc.value.status_code == 413


def test_limits():
    assert uploads.LOGO_MAX_BYTES == 5 * 1024 * 1024
    assert uploads.DOCUMENT_MAX_BYTES == 25 * 1024 * 1024


@pytest.mark.parametrize("data,name,expected", [
    (PNG, "logo.png", ("png", "image/png")),
    (PNG, "logo.jpg", ("png", "image/png")),
    (JPEG, "logo.jpeg", ("jpeg", "image/jpeg")),
    (JPEG, "logo.JPG", ("jpg", "image/jpeg")),
    (JPEG, "IMG_1234", ("jpg", "image/jpeg")),
    (GIF, "logo.gif", ("gif", "image/gif")),
    (WEBP, "logo.webp", ("webp", "image/webp")),
    (b"\0\0unknown", "logo.png", ("png", "image/png")),
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "logo.svg", None),
    (b"<html><script>alert(1)</script>", "logo.html", None),
    (b"\0\0\0\x18ftypheic", "photo.heic", None),
])
def test_logo_type(data, name, expected):
    assert uploads.logo_type(data, name) == expected


class _RecordingStorage:
    def __init__(self):
        self.created = 0
        self.uploads = []

    def create_bucket(self, *_a, **_kw):
        self.created += 1
        raise Exception("The resource already exists")

    def from_(self, _bucket):
        return self

    def remove(self, *_a, **_kw):
        return None

    def upload(self, path, data, file_options=None):
        self.uploads.append((path, data, file_options))

    def get_public_url(self, path):
        return f"http://fake/{path}"


@pytest.fixture
def logo_env(monkeypatch):
    storage = _RecordingStorage()
    fake = FakeSupabase({"user_profiles": [{"id": "user-A"}]})
    fake.storage = storage
    fake.auth = SimpleNamespace(get_user=lambda _t: SimpleNamespace(user=SimpleNamespace(id="user-A")))
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "_logo_bucket_checked", False)
    return storage


def _auth_req():
    return _req(headers={"authorization": "Bearer t"})


async def test_logo_upload_uses_detected_type_and_creates_bucket_once(logo_env):
    r1 = await profile_router.upload_logo(_auth_req(), _upload(PNG, "logo.png"))
    r2 = await profile_router.upload_logo(_auth_req(), _upload(JPEG, "evil.html"))
    assert r1["logo_url"] == "http://fake/user-A/logo.png"
    assert r2["logo_url"] == "http://fake/user-A/logo.jpg"
    assert logo_env.created == 1
    assert logo_env.uploads[1][2]["content-type"] == "image/jpeg"


async def test_logo_upload_rejects_svg(logo_env):
    with pytest.raises(HTTPException) as exc:
        await profile_router.upload_logo(_auth_req(), _upload(b"<svg/>", "logo.svg"))
    assert exc.value.status_code == 400
    assert not logo_env.uploads


async def test_logo_upload_rejects_oversize(logo_env):
    big = PNG + b"\0" * uploads.LOGO_MAX_BYTES
    with pytest.raises(HTTPException) as exc:
        await profile_router.upload_logo(_auth_req(), _upload(big, "logo.png"))
    assert exc.value.status_code == 413
    assert not logo_env.uploads


async def test_logo_upload_accepts_4mb_photo(logo_env):
    photo = JPEG + b"\0" * (4 * 1024 * 1024)
    res = await profile_router.upload_logo(_auth_req(), _upload(photo, "IMG_0001.jpg"))
    assert res["success"] is True


async def test_receipt_upload_413_passes_through(monkeypatch):
    from app.routers import expenses as expenses_router
    fake = FakeSupabase({"expenses": [{"id": "e-1", "user_id": "user-A"}]})
    monkeypatch.setattr(expenses_router, "supabase", fake)
    monkeypatch.setattr(expenses_router, "get_user_id", lambda _r: "user-A")
    monkeypatch.setattr(uploads, "DOCUMENT_MAX_BYTES", 10)
    monkeypatch.setattr(expenses_router, "DOCUMENT_MAX_BYTES", 10)
    with pytest.raises(HTTPException) as exc:
        await expenses_router.upload_receipt("e-1", _req(), _upload(b"x" * 11, "r.jpg"))
    assert exc.value.status_code == 413


# ── PDF markup escaping ────────────────────────────────────────
_HOSTILE = "A & B <Co> </para><font size=80>x"


def _profile():
    return {
        "business_name": _HOSTILE, "full_name": "Jan <b>", "address": "Straat 1 & 2",
        "postcode": "1234 AB", "city": None, "kvk_number": "<1>", "btw_number": "NL&1",
        "iban": "NL00 <BANK>", "bic": "AB&C", "logo_url": None,
        "invoice_footer": "Line 1 & co\nLine 2",
    }


def _client():
    return {
        "company_name": _HOSTILE, "contact_name": "<script>", "address": "a < b",
        "postcode": None, "city": "Den & Bosch", "email": "x&y@z.nl",
        "kvk_number": "<k>", "btw_number": "&",
    }


def test_invoice_pdf_renders_hostile_text():
    invoice = {
        "invoice_number": "2026-<01>&", "invoice_date": "2026-01-01",
        "due_date": "2026-01-15", "status": "sent",
        "subtotal_ex_btw": 10, "btw_amount": 2.1, "total_incl_btw": 12.1,
    }
    lines = [{"description": "<b>work</b> & more", "quantity": 1,
              "unit_price_ex_btw": 10, "btw_rate": 21, "line_total_ex_btw": 10}]
    pdf = pdf_router._generate_pdf(invoice, lines, _profile(), _client(), "me&<x>@b.nl")
    assert pdf.startswith(b"%PDF")


def test_quote_pdf_renders_hostile_text():
    quote = {
        "quote_number": "Q-<1>&", "quote_date": "2026-01-01", "valid_until": "<soon>",
        "status": "sent", "subtotal_ex_btw": 10, "btw_amount": 2.1, "total_incl_btw": 12.1,
    }
    lines = [{"description": "x & y", "quantity": 1, "unit_price_ex_btw": 10,
              "btw_rate": 21, "line_total_ex_btw": 10}]
    pdf = quotes_router._generate_quote_pdf(quote, lines, _profile(), _client(), "me&<x>@b.nl")
    assert pdf.startswith(b"%PDF")


def test_markup_escapes_once():
    assert pdf_router._markup("A & <B>") == "A &amp; &lt;B&gt;"
    assert pdf_router._markup(None) == ""
    assert pdf_router._markup(12) == "12"
