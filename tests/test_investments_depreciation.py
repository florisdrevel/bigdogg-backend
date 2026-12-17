"""Depreciation helpers, the scan → investment suggestion rule, and the
expense → investment conversion + receipt upload endpoints."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import investments as investments_router
from app.services import depreciation
from app.services import receipts
from app.services import tenant_db
from app.services.depreciation import annual_depreciation, suggest_investment
from tests.fake_supabase import FakeSupabase


@pytest.mark.parametrize("amount,category,description,expected", [
    (450.0, "equipment", "Laptop", False),
    (300.0, None, "MacBook Pro", False),
    (450.01, None, None, True),
    (1200.0, "general", "Diverse spullen", True),
    (1200.0, "software", "Adobe licentie", True),
    (899.0, "office", "Bureaustoel", True),
    (950.0, "travel", "Vliegticket Lissabon", False),
    (950.0, "food", "Teamdiner", False),
    (1500.0, "other", "Nieuwe laptop voor werk", True),
    (1500.0, "travel", "Laptop gekocht op Schiphol", True),
    ("abc", None, None, False),
])
def test_suggest_investment(amount, category, description, expected):
    assert suggest_investment(amount, category, description) is expected


def test_annual_depreciation_linear_5_years():
    invs = [
        {"description": "Laptop", "amount": 1500, "purchase_date": "2024-03-01", "depreciation_years": 5},
        {"description": "Bus", "amount": 20000, "purchase_date": "2019-01-01", "depreciation_years": 5},
        {"description": "Desk", "amount": 1000, "purchase_date": "2026-01-01", "depreciation_years": None},
    ]
    total, items = annual_depreciation(invs, 2026)
    assert total == 500.0
    assert [i["description"] for i in items] == ["Laptop", "Desk"]
    assert items[0]["amount"] == 300.0
    assert annual_depreciation(invs, 2031) == (0.0, [])


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase({
        "expenses": [
            {"id": "e-A", "user_id": "user-A", "description": "MacBook Pro", "amount_ex_btw": 2000.0,
             "expense_date": "2026-11-02", "category": "general", "receipt_url": "user-A/e-A.pdf"},
        ],
        "investments": [{"id": "i-A", "user_id": "user-A", "amount": 900, "purchase_date": "2026-01-01",
                         "description": "Desk", "receipt_url": "user-A/investment-i-A.jpg"}],
    })
    for mod in (investments_router, tenant_db, receipts):
        monkeypatch.setattr(mod, "supabase", fake)
    from app.routers import expenses as expenses_router
    monkeypatch.setattr(expenses_router, "supabase", fake)
    monkeypatch.setattr(investments_router, "schedule_reconcile", lambda _uid: None)
    return fake


def _as_user(monkeypatch, uid):
    monkeypatch.setattr(investments_router, "get_user_id", lambda _req, _uid=uid: _uid)


def _req(body=None):
    async def _json():
        if body is None:
            raise ValueError("no body")
        return body
    return SimpleNamespace(json=_json)


async def test_convert_expense_to_investment(db, monkeypatch):
    _as_user(monkeypatch, "user-A")
    res = await investments_router.convert_expense_to_investment("e-A", _req())
    inv = res["investment"]
    assert inv["amount"] == 2000.0
    assert inv["purchase_date"] == "2026-11-02"
    assert inv["depreciation_years"] == 5
    assert inv["receipt_url"] == "user-A/e-A.pdf"
    assert inv["depreciation_schedule"][0] == {"year": 2026, "amount": 400.0, "cumulative": 400.0, "remaining": 1600.0}
    assert db.rows("expenses") == []
    assert len(db.rows("investments")) == 2


async def test_convert_foreign_expense_404s(db, monkeypatch):
    _as_user(monkeypatch, "user-B")
    with pytest.raises(HTTPException) as exc:
        await investments_router.convert_expense_to_investment("e-A", _req({"depreciation_years": 5}))
    assert exc.value.status_code == 404
    assert len(db.rows("expenses")) == 1
    assert len(db.rows("investments")) == 1


async def test_insert_falls_back_without_receipt_column(db, monkeypatch):
    real_table = db.table

    class _NoReceiptColumn:
        def __init__(self, q):
            self._q = q

        def insert(self, data):
            if "receipt_url" in data:
                raise Exception("column investments.receipt_url does not exist")
            return self._q.insert(data)

    monkeypatch.setattr(db, "table", lambda name: _NoReceiptColumn(real_table(name)) if name == "investments" else real_table(name))
    inv = investments_router._insert_investment({"user_id": "user-A", "amount": 600, "receipt_url": "x"})
    assert inv == {"user_id": "user-A", "amount": 600}


async def test_get_investments_signs_receipt_url(db, monkeypatch):
    _as_user(monkeypatch, "user-A")
    res = await investments_router.get_investments(_req())
    assert res["investments"][0]["receipt_url"].startswith("http://fake/user-A/investment-i-A.jpg")


async def test_upload_receipt_foreign_investment_404s(db, monkeypatch):
    _as_user(monkeypatch, "user-B")
    file = SimpleNamespace(filename="r.jpg", content_type="image/jpeg")
    with pytest.raises(HTTPException) as exc:
        await investments_router.upload_investment_receipt("i-A", _req(), file)
    assert exc.value.status_code == 404


async def test_upload_receipt_stores_path(db, monkeypatch):
    _as_user(monkeypatch, "user-A")

    chunks = [b"%PDF"]

    async def _read(size=-1):
        return chunks.pop(0) if chunks else b""

    file = SimpleNamespace(filename="factuur.pdf", content_type="application/pdf", read=_read)
    res = await investments_router.upload_investment_receipt("i-A", _req(), file)
    assert db.rows("investments")[0]["receipt_url"] == "user-A/investment-i-A.pdf"
    assert res["receipt_url"].startswith("http://fake/user-A/investment-i-A.pdf")


def test_threshold_constant():
    assert depreciation.DEPRECIATION_THRESHOLD == 450.0
