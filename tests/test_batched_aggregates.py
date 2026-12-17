"""The batched /projects, /overview/annual and get_year_data must return
exactly what the per-quarter / per-project versions returned."""
import copy
from types import SimpleNamespace

import pytest

from app.routers import annual_report, hours, overview, projects, trips
from tests import legacy_aggregates as legacy
from tests.fake_supabase import FakeSupabase

U = "user-A"


def _inv(id_, date_, status="sent", sub=0.0, btw=0.0, project=None, user=U):
    return {"id": id_, "user_id": user, "invoice_date": date_, "status": status,
            "subtotal_ex_btw": sub, "btw_amount": btw,
            "total_incl_btw": None if sub is None else round((sub or 0) + (btw or 0), 2),
            "invoice_number": id_, "project_id": project}


def _exp(id_, date_, ex=0.0, btw=0.0, cat="general", project=None, user=U):
    return {"id": id_, "user_id": user, "expense_date": date_, "amount_ex_btw": ex,
            "btw_amount": btw, "category": cat, "project_id": project}


TABLES = {
    "projects": [
        {"id": "p1", "user_id": U, "name": "One", "created_at": "2026-01-03"},
        {"id": "p2", "user_id": U, "name": "Two", "created_at": "2026-02-03"},
        {"id": "p3", "user_id": U, "name": "Empty", "created_at": "2026-03-03"},
        {"id": "pB", "user_id": "user-B", "name": "Other", "created_at": "2026-01-01"},
    ],
    "invoices": [
        _inv("i-jan1", "2026-01-01", sub=100.10, btw=21.02, project="p1"),
        _inv("i-mar31", "2026-03-31", sub=0.1, btw=0.2, project="p1"),
        _inv("i-apr1", "2026-04-01", status="paid", sub=0.2, btw=0.1, project="p2"),
        _inv("i-jun30", "2026-06-30", status="overdue", sub=1234.565, btw=259.26),
        _inv("i-jul1", "2026-07-01", sub=33.333, btw=7.0, project="p2"),
        _inv("i-sep30", "2026-09-30", sub=None, btw=None, project="p2"),
        _inv("i-oct1", "2026-10-01", sub=10.005, btw=2.1),
        _inv("i-dec31", "2026-12-31", sub=99.99, btw=21.0, project="p1"),
        _inv("i-draft", "2026-05-05", status="draft", sub=5000, btw=1050, project="p1"),
        _inv("i-nostatus", "2026-05-06", status=None, sub=7.77, btw=1.63, project="p2"),
        _inv("i-prev", "2025-12-31", sub=50, btw=10.5, project="p1"),
        _inv("i-next", "2027-01-01", sub=60, btw=12.6, project="p2"),
        _inv("i-nodate", None, sub=70, btw=14.7),
        _inv("i-gone", "2026-02-02", sub=11, btw=2.31, project="p-deleted"),
        _inv("i-B", "2026-02-02", sub=999, btw=209.79, project="pB", user="user-B"),
    ],
    "expenses": [
        _exp("e-jan1", "2026-01-01", 10.01, 2.1, "software", project="p1"),
        _exp("e-mar31", "2026-03-31", 0.1, 0.02, "travel"),
        _exp("e-apr1", "2026-04-01", 0.2, 0.04, "travel", project="p2"),
        _exp("e-jun30", "2026-06-30", None, None, "office"),
        _exp("e-sep30", "2026-09-30", 45.455, 9.55, "software", project="p1"),
        _exp("e-oct1", "2026-10-01", 3.333, 0.7, "food"),
        _exp("e-dec31", "2026-12-31", 12.5, 2.63, "materials", project="p2"),
        _exp("e-prev", "2025-12-31", 99, 20.79, "travel", project="p1"),
        _exp("e-next", "2027-01-01", 88, 18.48, "travel"),
        _exp("e-B", "2026-03-03", 77, 16.17, "travel", project="pB", user="user-B"),
    ],
    "invoice_lines": [
        {"id": "l1", "invoice_id": "i-jan1", "quantity": 2, "unit": "day", "description": "Dev",
         "unit_price_ex_btw": 800},
        {"id": "l2", "invoice_id": "i-jan1", "quantity": 3.5, "unit": "hour", "description": "Call",
         "unit_price_ex_btw": 95},
        {"id": "l3", "invoice_id": "i-mar31", "quantity": 1, "unit": None, "description": "Fixed",
         "unit_price_ex_btw": 0.1},
        {"id": "l4", "invoice_id": "i-apr1", "quantity": 0.25, "unit": "HOUR", "description": "x",
         "unit_price_ex_btw": 0.8},
        {"id": "l5", "invoice_id": "i-jul1", "quantity": None, "unit": "day", "description": "y",
         "unit_price_ex_btw": 1},
        {"id": "l6", "invoice_id": "i-draft", "quantity": 10, "unit": "day", "description": "z",
         "unit_price_ex_btw": 500},
        {"id": "l7", "invoice_id": "i-dec31", "quantity": 1.333, "unit": "hour", "description": "w",
         "unit_price_ex_btw": 75},
        {"id": "l8", "invoice_id": "i-nostatus", "quantity": 4, "unit": "hour", "description": "v",
         "unit_price_ex_btw": 1.94},
        {"id": "l9", "invoice_id": "i-B", "quantity": 99, "unit": "day", "description": "u",
         "unit_price_ex_btw": 10},
    ],
    "hours": [
        {"id": "h1", "user_id": U, "date": "2026-01-15", "hours": 7.5, "project_id": "p1"},
        {"id": "h2", "user_id": U, "date": "2026-12-31", "hours": 0.1, "project_id": "p2"},
        {"id": "h3", "user_id": U, "date": "2026-06-01", "hours": 0.2, "project_id": "p2"},
        {"id": "h4", "user_id": U, "date": "2025-12-31", "hours": 8, "project_id": "p-deleted"},
        {"id": "h5", "user_id": "user-B", "date": "2026-02-01", "hours": 40, "project_id": "pB"},
    ],
    "products": [
        {"id": "prod-1", "user_id": U, "name": "Dev", "unit": "day", "unit_price": 800},
    ],
    "investments": [
        {"id": "inv1", "user_id": U, "amount": 2500, "purchase_date": "2025-06-01",
         "depreciation_years": 5, "description": "Laptop"},
    ],
    "trip_registrations": [
        {"id": "t1", "user_id": U, "trip_date": "2026-03-31", "km": 120.4, "is_business": True},
        {"id": "t2", "user_id": U, "trip_date": "2026-04-01", "km": 30, "is_business": False},
    ],
}


class _CountingFake(FakeSupabase):
    def __init__(self, tables):
        super().__init__(tables)
        self.calls = []

    def table(self, name):
        self.calls.append(name)
        return super().table(name)


def _use(monkeypatch, tables=None):
    fake = _CountingFake(copy.deepcopy(tables or TABLES))
    for mod in (legacy, overview, annual_report, hours, trips, projects):
        monkeypatch.setattr(mod, "supabase", fake)
    return fake


@pytest.mark.parametrize("year", [2025, 2026, 2027])
def test_get_year_data_matches_per_quarter_version(monkeypatch, year):
    legacy_fake = _use(monkeypatch)
    old = legacy.get_year_data(U, year)
    old_calls = len(legacy_fake.calls)
    fake = _use(monkeypatch)
    new = annual_report.get_year_data(U, year)
    assert new == old
    assert len(fake.calls) == old_calls - 8


@pytest.mark.parametrize("year", [2025, 2026, 2027])
async def test_annual_overview_matches_per_quarter_version(monkeypatch, year):
    monkeypatch.setattr(overview, "get_user_id", lambda _r: U)
    legacy_fake = _use(monkeypatch)
    old = legacy.get_annual_overview(U, year)
    old_calls = len(legacy_fake.calls)
    fake = _use(monkeypatch)
    new = await overview.get_annual_overview(SimpleNamespace(), year=year)
    assert new == old
    assert len(fake.calls) == old_calls - 6


async def test_projects_match_per_project_version(monkeypatch):
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    legacy_fake = _use(monkeypatch)
    old = legacy.get_projects(U)
    old_calls = len(legacy_fake.calls)
    fake = _use(monkeypatch)
    new = await projects.get_projects(SimpleNamespace())
    assert new == old
    assert [p["id"] for p in new["projects"]] == ["p3", "p2", "p1"]
    assert old_calls == 1 + 3 * 5 - 1
    assert len(fake.calls) == 5


async def test_projects_line_failure_falls_back_per_project(monkeypatch):
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    legacy_fake = _use(monkeypatch)
    expected = legacy.get_projects(U)
    fake = _use(monkeypatch)
    real_table = fake.table
    state = {"failed": False}

    def table(name):
        q = real_table(name)
        if name == "invoice_lines" and not state["failed"]:
            state["failed"] = True

            def boom():
                raise RuntimeError("URI too long")
            q.execute = boom
        return q

    fake.table = table
    assert await projects.get_projects(SimpleNamespace()) == expected


async def test_projects_bad_hours_row_still_400(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    tables = copy.deepcopy(TABLES)
    tables["hours"].append({"id": "hx", "user_id": U, "date": "2026-01-01", "hours": None, "project_id": "p1"})
    _use(monkeypatch, tables)
    with pytest.raises(HTTPException) as exc:
        await projects.get_projects(SimpleNamespace())
    assert exc.value.status_code == 400


async def test_projects_chunk_large_id_lists(monkeypatch):
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    monkeypatch.setattr(projects, "IN_FILTER_CHUNK", 2)
    _use(monkeypatch)
    expected = legacy.get_projects(U)
    _use(monkeypatch)
    assert await projects.get_projects(SimpleNamespace()) == expected


def test_no_data_user_matches(monkeypatch):
    _use(monkeypatch)
    old = legacy.get_year_data("nobody", 2026)
    _use(monkeypatch)
    assert annual_report.get_year_data("nobody", 2026) == old


async def test_projects_chunking_really_splits_queries(monkeypatch):
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    monkeypatch.setattr(projects, "IN_FILTER_CHUNK", 2)
    fake = _use(monkeypatch)
    await projects.get_projects(SimpleNamespace())
    assert fake.calls.count("expenses") == 2
    assert fake.calls.count("hours") == 2


@pytest.mark.parametrize("year", [2025, 2026])
def test_get_year_data_large_year_uses_per_quarter_queries(monkeypatch, year):
    monkeypatch.setattr(overview, "BATCH_ROW_GUARD", 2)
    legacy_fake = _use(monkeypatch)
    old = legacy.get_year_data(U, year)
    old_calls = len(legacy_fake.calls)
    fake = _use(monkeypatch)
    assert annual_report.get_year_data(U, year) == old
    if year == 2026:
        assert len(fake.calls) == old_calls


async def test_annual_overview_large_year_uses_per_quarter_queries(monkeypatch):
    monkeypatch.setattr(overview, "get_user_id", lambda _r: U)
    monkeypatch.setattr(overview, "BATCH_ROW_GUARD", 2)
    _use(monkeypatch)
    old = legacy.get_annual_overview(U, 2026)
    fake = _use(monkeypatch)
    assert await overview.get_annual_overview(SimpleNamespace(), year=2026) == old
    assert fake.calls.count("invoices") >= 5


async def test_projects_large_batches_use_per_project_queries(monkeypatch):
    monkeypatch.setattr(projects, "get_user_id", lambda _r: U)
    monkeypatch.setattr(projects, "BATCH_ROW_GUARD", 2)
    _use(monkeypatch)
    expected = legacy.get_projects(U)
    fake = _use(monkeypatch)
    assert await projects.get_projects(SimpleNamespace()) == expected
    assert fake.calls.count("expenses") == 1 + 3


def test_timestamp_dates_bucket_like_the_range_queries(monkeypatch):
    tables = copy.deepcopy(TABLES)
    for row in tables["invoices"] + tables["expenses"]:
        key = "invoice_date" if "invoice_date" in row else "expense_date"
        if row[key]:
            row[key] = f"{row[key]}T00:00:00+00:00"
    tables["expenses"].append(_exp("e-late", "2026-03-31T09:30:00+00:00", 1, 0.21))
    _use(monkeypatch, tables)
    _, _, quarters = overview.year_rows_by_quarter(U, 2026, "id", "amount_ex_btw")
    q1_invoices = {i["id"] for i in quarters[0][0]}
    assert {"i-jan1", "i-mar31"} <= q1_invoices
    q1_dates = sorted(e["expense_date"] for e in quarters[0][1])
    assert "2026-03-31T00:00:00+00:00" in q1_dates
    assert "2026-03-31T09:30:00+00:00" not in q1_dates
    assert all("2026-03-31T09:30" not in e["expense_date"] for q in quarters for e in q[1])
