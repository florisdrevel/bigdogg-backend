"""Invoice design: per-user PDF font family (reportlab built-ins)."""
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.services.invoice_font import (
    INVOICE_FONTS, invoice_fonts, normalize_invoice_font, is_missing_column_error,
)
from app.routers import profile as profile_router
from app.routers import pdf as pdf_router
from app.routers import quotes as quotes_router
from tests.fake_supabase import FakeSupabase, _Query


def test_normalize_accepts_known_families_case_insensitive():
    assert normalize_invoice_font("Helvetica") == "Helvetica"
    assert normalize_invoice_font("times-roman") == "Times-Roman"
    assert normalize_invoice_font(" COURIER ") == "Courier"


def test_normalize_rejects_unknown():
    assert normalize_invoice_font(None) is None
    assert normalize_invoice_font("") is None
    assert normalize_invoice_font("Comic Sans") is None
    assert normalize_invoice_font("Times-Bold") is None


@pytest.mark.parametrize("family,bold,italic", [
    ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique"),
    ("Times-Roman", "Times-Bold", "Times-Italic"),
    ("Courier", "Courier-Bold", "Courier-Oblique"),
])
def test_variant_mapping(family, bold, italic):
    fonts = invoice_fonts({"invoice_font": family})
    assert fonts["regular"] == family
    assert fonts["bold"] == bold
    assert fonts["italic"] == italic


def test_fallback_to_helvetica_when_missing_or_unknown():
    assert invoice_fonts({})["regular"] == "Helvetica"
    assert invoice_fonts(None)["bold"] == "Helvetica-Bold"
    assert invoice_fonts({"invoice_font": "Wingdings"})["regular"] == "Helvetica"


def test_all_variants_are_reportlab_builtins():
    from reportlab.pdfbase.pdfmetrics import standardFonts
    for variants in INVOICE_FONTS.values():
        for name in variants.values():
            assert name in standardFonts


def test_profile_update_validates_font():
    assert profile_router.ProfileUpdate(invoice_font="courier").invoice_font == "Courier"
    assert profile_router.ProfileUpdate().invoice_font is None
    with pytest.raises(ValidationError):
        profile_router.ProfileUpdate(invoice_font="Arial")


def test_missing_column_detection():
    assert is_missing_column_error(
        Exception("Could not find the 'invoice_font' column of 'user_profiles' in the schema cache"),
        "invoice_font")
    assert not is_missing_column_error(Exception("network down"), "invoice_font")


async def test_upsert_persists_font(monkeypatch):
    fake = FakeSupabase({"user_profiles": [{"id": "u1"}]})
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "get_user_id", lambda _req: "u1")
    res = await profile_router.upsert_profile(
        profile_router.ProfileUpdate(invoice_font="Times-Roman"), SimpleNamespace())
    assert res["profile"]["invoice_font"] == "Times-Roman"
    assert fake.rows("user_profiles")[0]["invoice_font"] == "Times-Roman"


async def test_upsert_degrades_when_column_missing(monkeypatch):
    fake = FakeSupabase({"user_profiles": [{"id": "u1"}]})
    orig_execute = _Query.execute

    def execute(self):
        if self._update_patch and "invoice_font" in self._update_patch:
            raise Exception("Could not find the 'invoice_font' column of 'user_profiles' in the schema cache")
        return orig_execute(self)

    monkeypatch.setattr(_Query, "execute", execute)
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "get_user_id", lambda _req: "u1")
    res = await profile_router.upsert_profile(
        profile_router.ProfileUpdate(business_name="Acme", invoice_font="Courier"), SimpleNamespace())
    assert res["profile"]["business_name"] == "Acme"
    assert "invoice_font" not in fake.rows("user_profiles")[0]


async def test_upsert_other_errors_still_raise(monkeypatch):
    fake = FakeSupabase({"user_profiles": [{"id": "u1"}]})

    def execute(self):
        if self._update_patch:
            raise Exception("boom")
        return SimpleNamespace(data=[{"id": "u1"}])

    monkeypatch.setattr(_Query, "execute", execute)
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "get_user_id", lambda _req: "u1")
    with pytest.raises(HTTPException) as exc:
        await profile_router.upsert_profile(
            profile_router.ProfileUpdate(invoice_font="Courier"), SimpleNamespace())
    assert exc.value.status_code == 400


_PROFILE = {"business_name": "Acme", "full_name": "Jan", "iban": "NL00BANK0123456789"}
_CLIENT = {"company_name": "Klant BV"}
_LINE = {"description": "Werk", "quantity": 1, "unit_price_ex_btw": 100,
         "btw_rate": 21, "line_total_ex_btw": 100}


def _invoice_pdf(font):
    invoice = {"invoice_number": "F-001", "invoice_date": "2026-12-01",
               "due_date": "2026-12-31", "status": "sent",
               "subtotal_ex_btw": 100, "btw_amount": 21, "total_incl_btw": 121}
    return pdf_router._generate_pdf(invoice, [_LINE], {**_PROFILE, "invoice_font": font}, _CLIENT)


def _quote_pdf(font):
    quote = {"quote_number": "O-001", "quote_date": "2026-12-01",
             "valid_until": "2026-12-31", "status": "draft",
             "subtotal_ex_btw": 100, "btw_amount": 21, "total_incl_btw": 121}
    return quotes_router._generate_quote_pdf(quote, [_LINE], {**_PROFILE, "invoice_font": font}, _CLIENT)


@pytest.mark.parametrize("render", [_invoice_pdf, _quote_pdf])
@pytest.mark.parametrize("font,expected,absent", [
    ("Times-Roman", b"Times-Bold", b"Helvetica-Bold"),
    ("Courier", b"Courier-Bold", b"Helvetica-Bold"),
    ("Helvetica", b"Helvetica-Bold", b"Times-Roman"),
    (None, b"Helvetica-Bold", b"Courier"),
    ("bogus", b"Helvetica-Bold", b"Courier"),
])
def test_pdfs_use_chosen_font(render, font, expected, absent):
    data = render(font)
    assert data.startswith(b"%PDF")
    assert expected in data
    assert absent not in data


async def test_remove_logo_clears_only_own_profile(monkeypatch):
    fake = FakeSupabase({"user_profiles": [
        {"id": "u1", "logo_url": "http://fake/u1/logo.png"},
        {"id": "u2", "logo_url": "http://fake/u2/logo.png"},
    ]})
    monkeypatch.setattr(profile_router, "supabase", fake)
    monkeypatch.setattr(profile_router, "get_user_id", lambda _req: "u1")
    res = await profile_router.remove_logo(SimpleNamespace())
    assert res == {"success": True, "logo_url": None}
    rows = {r["id"]: r for r in fake.rows("user_profiles")}
    assert rows["u1"]["logo_url"] is None
    assert rows["u2"]["logo_url"] == "http://fake/u2/logo.png"
