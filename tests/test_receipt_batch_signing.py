"""Batched receipt signing returns exactly what the per-row loop did."""
import copy
from types import SimpleNamespace

import pytest

from app.routers import accountants as acc
from app.routers import expenses as expenses_router
from app.routers import investments as investments_router
from app.routers import reports as reports_router
from app.services import receipts
from tests.fake_supabase import FakeSupabase

PUBLIC = "https://x.supabase.co/storage/v1/object/public/receipts/"


class _SignStorage:
    def __init__(self, missing=(), batch_error=None):
        self.missing = set(missing)
        self.batch_error = batch_error
        self.single_calls = []
        self.batch_calls = []

    def from_(self, bucket):
        assert bucket == "receipts"
        return self

    def create_signed_url(self, path, ttl):
        self.single_calls.append(path)
        if path in self.missing:
            raise RuntimeError("Object not found")
        return {"signedURL": f"https://signed/{path}?ttl={ttl}"}

    def create_signed_urls(self, paths, ttl):
        self.batch_calls.append(list(paths))
        if self.batch_error:
            raise self.batch_error
        return [
            {"path": p, "error": "Object not found", "signedURL": None, "signedUrl": None}
            if p in self.missing else
            {"path": p, "error": None, "signedURL": f"https://signed/{p}?ttl={ttl}",
             "signedUrl": f"https://signed/{p}?ttl={ttl}"}
            for p in paths
        ]


@pytest.fixture
def storage(monkeypatch):
    s = _SignStorage()
    monkeypatch.setattr(receipts, "supabase", SimpleNamespace(storage=s))
    return s


VALUES = [
    "user-A/a.jpg",
    PUBLIC + "user-A/b.pdf",
    "user-A/a.jpg",
    "user-B/evil.jpg",
    "https://elsewhere.example/c.png",
    "user-A/../user-B/x.jpg",
    "",
    "user-A/missing.png",
]


def _old(values, owner):
    return {v: receipts.signed_receipt_url(v, owner) for v in values if v}


def test_batch_matches_single_item_results(storage):
    storage.missing = {"user-A/missing.png"}
    expected = _old(VALUES, "user-A")
    storage.single_calls.clear()
    got = receipts.signed_receipt_urls(VALUES, "user-A")
    assert got == expected
    assert storage.batch_calls == [["user-A/a.jpg", "user-A/b.pdf", "user-A/missing.png"]]
    assert storage.single_calls == ["user-A/missing.png"]


def test_failed_batch_falls_back_to_single_calls(storage):
    storage.batch_error = ValueError("signedURL none is not an allowed value")
    storage.missing = {"user-A/missing.png"}
    expected = _old(VALUES, "user-A")
    storage.single_calls.clear()
    assert receipts.signed_receipt_urls(VALUES, "user-A") == expected
    assert sorted(storage.single_calls) == ["user-A/a.jpg", "user-A/b.pdf", "user-A/missing.png"]


def test_storage_without_batch_support_falls_back(monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setattr(receipts, "supabase", fake)
    assert receipts.signed_receipt_urls(["user-A/a.jpg"], "user-A") == {
        "user-A/a.jpg": "http://fake/user-A/a.jpg?sig=stub"}


def test_large_lists_are_chunked(storage, monkeypatch):
    monkeypatch.setattr(receipts, "SIGN_BATCH_SIZE", 2)
    values = [f"user-A/{i}.jpg" for i in range(5)]
    got = receipts.signed_receipt_urls(values, "user-A")
    assert [len(c) for c in storage.batch_calls] == [2, 2, 1]
    assert all(got[v] for v in values)
    assert storage.single_calls == []


def test_empty_list_makes_no_call(storage):
    assert receipts.signed_receipt_urls([], "user-A") == {}
    assert storage.batch_calls == [] and storage.single_calls == []


def _expense_rows():
    return [
        {"id": "e1", "user_id": "user-A", "expense_date": "2026-03-01", "amount_ex_btw": 10,
         "btw_amount": 2.1, "btw_rate": 21, "receipt_url": "user-A/e1.jpg",
         "description": "x", "category": "general"},
        {"id": "e2", "user_id": "user-A", "expense_date": "2026-02-01", "amount_ex_btw": 5,
         "btw_amount": 0, "btw_rate": 0, "receipt_url": PUBLIC + "user-A/e2.pdf",
         "description": "y", "category": "general"},
        {"id": "e3", "user_id": "user-A", "expense_date": "2026-01-01", "amount_ex_btw": 7,
         "btw_amount": 0, "btw_rate": 0, "receipt_url": "user-A/gone.png",
         "description": "z", "category": "general"},
        {"id": "e4", "user_id": "user-A", "expense_date": "2026-01-05", "amount_ex_btw": 1,
         "btw_amount": 0, "btw_rate": 0, "receipt_url": None,
         "description": "w", "category": "general"},
    ]


def _old_expense_list(rows, owner):
    rows = copy.deepcopy(rows)
    for exp in rows:
        if exp.get("receipt_url"):
            signed = receipts.signed_receipt_url(exp["receipt_url"], owner)
            if signed:
                exp["receipt_url"] = signed
    return rows


async def test_get_expenses_output_unchanged(storage, monkeypatch):
    storage.missing = {"user-A/gone.png"}
    rows = _expense_rows()
    fake = FakeSupabase({"expenses": copy.deepcopy(rows)})
    monkeypatch.setattr(expenses_router, "supabase", fake)
    monkeypatch.setattr(expenses_router, "get_user_id", lambda _r: "user-A")
    expected = sorted(_old_expense_list(rows, "user-A"), key=lambda r: r["expense_date"], reverse=True)
    storage.single_calls.clear()
    got = await expenses_router.get_expenses(SimpleNamespace())
    assert got == {"expenses": expected}
    assert len(storage.batch_calls) == 1
    assert storage.single_calls == ["user-A/gone.png"]


async def test_get_investments_keeps_stored_value_on_failure(storage, monkeypatch):
    storage.missing = {"user-A/inv2.pdf"}
    fake = FakeSupabase({"investments": [
        {"id": "i1", "user_id": "user-A", "amount": 1000, "purchase_date": "2026-01-01",
         "depreciation_years": 5, "receipt_url": "user-A/inv1.pdf"},
        {"id": "i2", "user_id": "user-A", "amount": 500, "purchase_date": "2025-01-01",
         "depreciation_years": 5, "receipt_url": "user-A/inv2.pdf"},
    ]})
    monkeypatch.setattr(investments_router, "supabase", fake)
    monkeypatch.setattr(investments_router, "get_user_id", lambda _r: "user-A")
    got = (await investments_router.get_investments(SimpleNamespace()))["investments"]
    urls = {i["id"]: i["receipt_url"] for i in got}
    assert urls == {"i1": "https://signed/user-A/inv1.pdf?ttl=3600", "i2": "user-A/inv2.pdf"}


async def test_portal_expenses_sign_in_one_batch(storage, monkeypatch):
    fake = FakeSupabase({"expenses": [dict(r, user_id="owner-1",
                                           receipt_url=(r["receipt_url"] or "").replace("user-A", "owner-1") or None)
                                      for r in _expense_rows()]})
    monkeypatch.setattr(acc, "supabase", fake)
    monkeypatch.setattr(acc, "_resolve_portal_token", lambda _t, _r: {"user_id": "owner-1"})
    got = await acc.portal_expenses("tok", SimpleNamespace(), year=2026)
    signed = [e["receipt_url"] for e in got["expenses"] if e["receipt_url"]]
    assert all(u.startswith("https://signed/owner-1/") for u in signed)
    assert len(storage.batch_calls) == 1 and storage.single_calls == []


async def test_quarter_detail_output_unchanged(storage, monkeypatch):
    storage.missing = {"user-A/gone.png"}
    rows = _expense_rows()
    fake = FakeSupabase({"expenses": copy.deepcopy(rows), "invoices": []})
    monkeypatch.setattr(reports_router, "supabase", fake)
    monkeypatch.setattr(reports_router, "get_user_id", lambda _r: "user-A")
    expected = _old_expense_list(rows, "user-A")
    for exp in expected:
        amount_ex = float(exp.get("amount_ex_btw") or 0)
        rate = float(exp.get("btw_rate") or 0)
        exp["total_incl_btw"] = round(amount_ex * (1 + rate / 100), 2)
        exp["amount"] = round(amount_ex, 2)
    expected.sort(key=lambda r: r["expense_date"], reverse=True)
    got = await reports_router.get_quarter_detail(SimpleNamespace(), quarter=1, year=2026)
    assert got["expenses"] == expected
    assert len(storage.batch_calls) == 1
