"""Linking expenses to projects and listing a project's entries."""
from types import SimpleNamespace
import pytest
from fastapi import HTTPException

from app.routers import expenses as expenses_router
from app.routers import projects as projects_router
from app.routers.expenses import ExpenseProjectLink
from app.services import tenant_db
from tests.fake_supabase import FakeSupabase


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase({
        "projects": [
            {"id": "proj-A", "user_id": "user-A", "name": "Alice site"},
            {"id": "proj-B", "user_id": "user-B", "name": "Bob site"},
        ],
        "expenses": [
            {"id": "exp-A1", "user_id": "user-A", "description": "laptop", "amount_ex_btw": 100.0,
             "btw_rate": 21, "expense_date": "2026-11-01", "category": "general", "project_id": None},
            {"id": "exp-A2", "user_id": "user-A", "description": "train", "amount_ex_btw": 20.5,
             "btw_rate": 9, "expense_date": "2026-11-05", "category": "travel", "project_id": "proj-A"},
            {"id": "exp-B1", "user_id": "user-B", "description": "bob", "amount_ex_btw": 50.0,
             "btw_rate": 21, "expense_date": "2026-11-02", "category": "general", "project_id": None},
        ],
        "hours": [
            {"id": "h1", "user_id": "user-A", "hours": 3, "date": "2026-11-03", "description": "dev", "project_id": "proj-A"},
            {"id": "h2", "user_id": "user-A", "hours": 2, "date": "2026-11-04", "description": "other", "project_id": None},
        ],
    })
    for mod in (expenses_router, projects_router, tenant_db):
        monkeypatch.setattr(mod, "supabase", fake)
    return fake


def _as(monkeypatch, user_id):
    monkeypatch.setattr(expenses_router, "get_user_id", lambda _req: user_id)
    monkeypatch.setattr(projects_router, "get_user_id", lambda _req: user_id)


def _expense(db, expense_id):
    return next(e for e in db.rows("expenses") if e["id"] == expense_id)


async def test_link_existing_expense_to_own_project(db, monkeypatch):
    _as(monkeypatch, "user-A")
    result = await expenses_router.set_expense_project(
        "exp-A1", ExpenseProjectLink(project_id="proj-A"), SimpleNamespace())
    assert result["success"] is True
    assert _expense(db, "exp-A1")["project_id"] == "proj-A"


async def test_unlink_expense(db, monkeypatch):
    _as(monkeypatch, "user-A")
    await expenses_router.set_expense_project("exp-A2", ExpenseProjectLink(project_id=None), SimpleNamespace())
    assert _expense(db, "exp-A2")["project_id"] is None


async def test_link_to_foreign_project_404s(db, monkeypatch):
    _as(monkeypatch, "user-A")
    with pytest.raises(HTTPException) as exc:
        await expenses_router.set_expense_project(
            "exp-A1", ExpenseProjectLink(project_id="proj-B"), SimpleNamespace())
    assert exc.value.status_code == 404
    assert _expense(db, "exp-A1")["project_id"] is None


async def test_link_foreign_expense_404s(db, monkeypatch):
    _as(monkeypatch, "user-A")
    with pytest.raises(HTTPException) as exc:
        await expenses_router.set_expense_project(
            "exp-B1", ExpenseProjectLink(project_id="proj-A"), SimpleNamespace())
    assert exc.value.status_code == 404
    assert _expense(db, "exp-B1")["project_id"] is None


async def test_project_entries_lists_expenses_and_hours(db, monkeypatch):
    _as(monkeypatch, "user-A")
    await expenses_router.set_expense_project("exp-A1", ExpenseProjectLink(project_id="proj-A"), SimpleNamespace())
    result = await projects_router.get_project_entries("proj-A", SimpleNamespace())
    assert [e["id"] for e in result["expenses"]] == ["exp-A2", "exp-A1"]
    assert [h["id"] for h in result["hours"]] == ["h1"]
    assert result["total_expenses"] == 120.5
    assert result["manual_hours"] == 3.0


async def test_project_entries_foreign_project_404s(db, monkeypatch):
    _as(monkeypatch, "user-B")
    with pytest.raises(HTTPException) as exc:
        await projects_router.get_project_entries("proj-A", SimpleNamespace())
    assert exc.value.status_code == 404
