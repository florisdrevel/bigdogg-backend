from fastapi import APIRouter, HTTPException, Request
from app.database import supabase
from app.services.user_auth import get_user_id
from app.services.tenant_db import require_owned_id

router = APIRouter()

HOURS_PER_DAY = 9.0
IN_FILTER_CHUNK = 100
# PostgREST caps each response (1000 rows by default). A batch that comes
# close may have been cut where the per-project queries were not, so it is
# re-read with the original per-project queries.
BATCH_ROW_GUARD = 500


def _calc_invoice_hours_for_project(project_id: str, user_id: str) -> float:
    """
    unit='day'  -> quantity * 9 hours
    unit='hour' -> quantity * 1 hour
    anything else -> 0
    """
    try:
        inv_result = supabase.table("invoices")\
            .select("id")\
            .eq("user_id", user_id)\
            .eq("project_id", project_id)\
            .neq("status", "draft")\
            .execute()
        invoices = inv_result.data or []
        if not invoices:
            return 0.0

        inv_ids = [i["id"] for i in invoices]
        lines_result = supabase.table("invoice_lines")\
            .select("quantity, unit")\
            .in_("invoice_id", inv_ids)\
            .execute()

        total = 0.0
        for line in (lines_result.data or []):
            unit = (line.get("unit") or "fixed").lower()
            qty = float(line.get("quantity", 0) or 0)
            if unit == "day":
                total += qty * HOURS_PER_DAY
            elif unit == "hour":
                total += qty
        return round(total, 2)
    except Exception as e:
        print(f"Error calculating invoice hours for project {project_id}: {e}")
        return 0.0


def _chunks(values: list):
    size = IN_FILTER_CHUNK
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _rows_by_project(table: str, columns: str, user_id: str, project_ids: list,
                     exclude_drafts: bool = False) -> dict:
    grouped: dict = {pid: [] for pid in project_ids}

    def rows(project_filter):
        query = project_filter(supabase.table(table).select(columns).eq("user_id", user_id))
        if exclude_drafts:
            query = query.neq("status", "draft")
        return query.execute().data or []

    for chunk in _chunks(project_ids):
        batch = rows(lambda q: q.in_("project_id", chunk))
        if len(batch) >= BATCH_ROW_GUARD:
            for pid in chunk:
                grouped[pid] = rows(lambda q: q.eq("project_id", pid))
            continue
        for row in batch:
            if row.get("project_id") in grouped:
                grouped[row["project_id"]].append(row)
    return grouped


def _invoice_hours_by_project(invoices_by_project: dict, user_id: str) -> dict:
    """Same result as _calc_invoice_hours_for_project per project, from one
    invoice_lines lookup. Falls back to the per-project helper if that
    lookup fails, so a failure stays scoped the way it was."""
    project_of = {
        inv["id"]: pid
        for pid, invoices in invoices_by_project.items()
        for inv in invoices
    }
    totals = {pid: 0.0 for pid in invoices_by_project}
    try:
        for chunk in _chunks(list(project_of)):
            lines = supabase.table("invoice_lines")\
                .select("invoice_id, quantity, unit")\
                .in_("invoice_id", chunk)\
                .execute()
            if len(lines.data or []) >= BATCH_ROW_GUARD:
                raise RuntimeError(f"{len(lines.data)} invoice lines in one batch")
            for line in (lines.data or []):
                pid = project_of.get(line.get("invoice_id"))
                if pid is None:
                    continue
                unit = (line.get("unit") or "fixed").lower()
                qty = float(line.get("quantity", 0) or 0)
                if unit == "day":
                    totals[pid] += qty * HOURS_PER_DAY
                elif unit == "hour":
                    totals[pid] += qty
    except Exception as e:
        print(f"Batched invoice hours failed, computing per project: {e}")
        return {
            pid: _calc_invoice_hours_for_project(pid, user_id) if invoices else 0.0
            for pid, invoices in invoices_by_project.items()
        }
    return {pid: round(total, 2) for pid, total in totals.items()}


@router.get("/")
async def get_projects(request: Request):
    user_id = get_user_id(request)
    try:
        result = supabase.table("projects").select("*")\
            .eq("user_id", user_id)\
            .order("created_at", desc=True)\
            .execute()
        projects = result.data or []
        project_ids = list(dict.fromkeys(p["id"] for p in projects))

        invoices_by_project = _rows_by_project(
            "invoices", "id, project_id, subtotal_ex_btw, status", user_id, project_ids,
            exclude_drafts=True)
        expenses_by_project = _rows_by_project(
            "expenses", "project_id, amount_ex_btw", user_id, project_ids)
        hours_by_project = _rows_by_project(
            "hours", "project_id, hours", user_id, project_ids)
        invoice_hours_by_project = _invoice_hours_by_project(invoices_by_project, user_id)

        for proj in projects:
            pid = proj["id"]

            inv = invoices_by_project[pid]
            proj["invoice_count"] = len(inv)
            proj["total_revenue"] = round(sum(float(i["subtotal_ex_btw"] or 0) for i in inv), 2)

            exp = expenses_by_project[pid]
            proj["expense_count"] = len(exp)
            proj["total_expenses"] = round(sum(float(e["amount_ex_btw"] or 0) for e in exp), 2)
            proj["profit"] = round(proj["total_revenue"] - proj["total_expenses"], 2)

            manual_hours = round(sum(float(h["hours"]) for h in hours_by_project[pid]), 2)
            invoice_hours = invoice_hours_by_project[pid]

            proj["total_hours"] = round(manual_hours + invoice_hours, 2)
            proj["manual_hours"] = manual_hours
            proj["invoice_hours"] = invoice_hours

        return {"projects": projects}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/")
async def create_project(request: Request):
    user_id = get_user_id(request)
    try:
        body = await request.json()
        name = body.get("name", "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Project name is required")
        result = supabase.table("projects").insert({
            "user_id": user_id,
            "name": name,
            "description": body.get("description", ""),
            "status": body.get("status", "active"),
            "color": body.get("color", "#1B3A4B"),
        }).execute()
        return {"success": True, "project": result.data[0] if result.data else {}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{project_id}/entries")
async def get_project_entries(project_id: str, request: Request):
    user_id = get_user_id(request)
    try:
        require_owned_id("projects", project_id, user_id)
        exp = supabase.table("expenses")\
            .select("id, description, amount_ex_btw, btw_rate, btw_amount, expense_date, category")\
            .eq("user_id", user_id)\
            .eq("project_id", project_id)\
            .order("expense_date", desc=True)\
            .execute()
        hrs = supabase.table("hours")\
            .select("id, hours, date, description")\
            .eq("user_id", user_id)\
            .eq("project_id", project_id)\
            .order("date", desc=True)\
            .execute()
        expenses = exp.data or []
        hours = hrs.data or []
        return {
            "expenses": expenses,
            "hours": hours,
            "total_expenses": round(sum(float(e.get("amount_ex_btw") or 0) for e in expenses), 2),
            "manual_hours": round(sum(float(h.get("hours") or 0) for h in hours), 2),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/{project_id}")
async def update_project(project_id: str, request: Request):
    user_id = get_user_id(request)
    try:
        body = await request.json()
        update = {k: v for k, v in body.items() if k in ["name", "description", "status", "color"]}
        if not update:
            raise HTTPException(status_code=400, detail="No valid fields to update")
        supabase.table("projects").update(update)\
            .eq("id", project_id).eq("user_id", user_id).execute()
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{project_id}")
async def delete_project(project_id: str, request: Request):
    user_id = get_user_id(request)
    try:
        supabase.table("invoices").update({"project_id": None})\
            .eq("project_id", project_id).eq("user_id", user_id).execute()
        supabase.table("expenses").update({"project_id": None})\
            .eq("project_id", project_id).eq("user_id", user_id).execute()
        supabase.table("projects").delete()\
            .eq("id", project_id).eq("user_id", user_id).execute()
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))