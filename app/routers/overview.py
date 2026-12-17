from fastapi import APIRouter, HTTPException, Request
from app.database import supabase
from app.services.user_auth import get_user_id
from app.constants.tax_rates import estimate_income_tax_reserve, URENCRITERIUM_HOURS
from app.routers.hours import _calc_invoice_hours
from app.routers.trips import year_km_total
from app.services.depreciation import annual_depreciation
from datetime import date

router = APIRouter()


def get_quarter_dates(year: int, quarter: int):
    quarters = {
        1: ("01-01", "03-31"),
        2: ("04-01", "06-30"),
        3: ("07-01", "09-30"),
        4: ("10-01", "12-31"),
    }
    start, end = quarters[quarter]
    return f"{year}-{start}", f"{year}-{end}"


# PostgREST caps each response (1000 rows by default). A year or a batch
# that comes close may have been cut where the per-quarter queries were not,
# so those fall back to the original queries.
BATCH_ROW_GUARD = 500


def _within(value, start_date: str, end_date: str) -> bool:
    value = value or ""
    if len(value) > 10 and value[:10] == end_date and not value[11:].strip("0:.+Z"):
        return True
    return start_date <= value <= end_date


def _quarter_invoices(user_id: str, columns: str, start_date: str, end_date: str) -> list:
    return supabase.table("invoices")\
        .select(columns)\
        .eq("user_id", user_id)\
        .gte("invoice_date", start_date)\
        .lte("invoice_date", end_date)\
        .neq("status", "draft")\
        .execute().data


def _quarter_expenses(user_id: str, columns: str, start_date: str, end_date: str) -> list:
    return supabase.table("expenses")\
        .select(columns)\
        .eq("user_id", user_id)\
        .gte("expense_date", start_date)\
        .lte("expense_date", end_date)\
        .execute().data


def year_rows_by_quarter(user_id: str, year: int, invoice_cols: str, expense_cols: str):
    """Non-draft invoices and all expenses of `year` in one query each,
    split into quarters with the same inclusive bounds the per-quarter
    queries used."""
    year_start, year_end = f"{year}-01-01", f"{year}-12-31"
    invoices = _quarter_invoices(user_id, f"{invoice_cols}, invoice_date", year_start, year_end)
    expenses = _quarter_expenses(user_id, f"{expense_cols}, expense_date", year_start, year_end)
    batched = len(invoices) < BATCH_ROW_GUARD and len(expenses) < BATCH_ROW_GUARD
    quarters = []
    for q in range(1, 5):
        start_date, end_date = get_quarter_dates(year, q)
        if batched:
            quarters.append((
                [i for i in invoices if _within(i.get("invoice_date"), start_date, end_date)],
                [e for e in expenses if _within(e.get("expense_date"), start_date, end_date)],
            ))
        else:
            quarters.append((
                _quarter_invoices(user_id, invoice_cols, start_date, end_date),
                _quarter_expenses(user_id, expense_cols, start_date, end_date),
            ))
    return invoices, expenses, quarters


@router.get("/quarterly")
async def get_quarterly_overview(request: Request, year: int = None, quarter: int = None):
    user_id = get_user_id(request)

    today = date.today()
    if year is None:
        year = today.year
    if quarter is None:
        quarter = (today.month - 1) // 3 + 1

    start_date, end_date = get_quarter_dates(year, quarter)

    try:
        invoices = supabase.table("invoices")\
            .select("subtotal_ex_btw, btw_amount, total_incl_btw, status")\
            .eq("user_id", user_id)\
            .gte("invoice_date", start_date)\
            .lte("invoice_date", end_date)\
            .neq("status", "draft")\
            .execute()

        expenses = supabase.table("expenses")\
            .select("amount_ex_btw, btw_amount")\
            .eq("user_id", user_id)\
            .gte("expense_date", start_date)\
            .lte("expense_date", end_date)\
            .execute()

        revenue_ex_btw = sum(float(i.get("subtotal_ex_btw") or 0) for i in invoices.data)
        revenue_btw = sum(float(i.get("btw_amount") or 0) for i in invoices.data)
        paid_revenue = sum(float(i.get("total_incl_btw") or 0) for i in invoices.data if i.get("status") == "paid")
        outstanding = sum(float(i.get("total_incl_btw") or 0) for i in invoices.data if i.get("status") in ["sent", "overdue"])

        expenses_ex_btw = sum(float(e.get("amount_ex_btw") or 0) for e in expenses.data)
        expenses_btw = sum(float(e.get("btw_amount") or 0) for e in expenses.data)

        btw_to_pay = round(revenue_btw - expenses_btw, 2)

        return {
            "year": year,
            "quarter": quarter,
            "period": f"Q{quarter} {year}",
            "start_date": start_date,
            "end_date": end_date,
            "revenue_ex_btw": round(revenue_ex_btw, 2),
            "revenue_btw": round(revenue_btw, 2),
            "revenue_total": round(revenue_ex_btw + revenue_btw, 2),
            "paid_revenue": round(paid_revenue, 2),
            "outstanding": round(outstanding, 2),
            "expenses_ex_btw": round(expenses_ex_btw, 2),
            "expenses_btw": round(expenses_btw, 2),
            "expenses_total": round(expenses_ex_btw + expenses_btw, 2),
            "btw_to_pay": btw_to_pay,
            "invoice_count": len(invoices.data),
            "expense_count": len(expenses.data),
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/annual")
async def get_annual_overview(request: Request, year: int = None):
    user_id = get_user_id(request)

    today = date.today()
    if year is None:
        year = today.year - 1 if today.month < 3 else today.year

    _, _, rows_by_quarter = year_rows_by_quarter(
        user_id, year,
        "subtotal_ex_btw, btw_amount, total_incl_btw, status",
        "amount_ex_btw, btw_amount",
    )
    quarters = []
    for q, (invoices, expenses) in enumerate(rows_by_quarter, start=1):
        revenue_ex_btw = sum(float(i.get("subtotal_ex_btw") or 0) for i in invoices)
        revenue_btw = sum(float(i.get("btw_amount") or 0) for i in invoices)
        expenses_ex_btw = sum(float(e.get("amount_ex_btw") or 0) for e in expenses)
        expenses_btw = sum(float(e.get("btw_amount") or 0) for e in expenses)

        quarters.append({
            "quarter": q,
            "revenue_ex_btw": round(revenue_ex_btw, 2),
            "revenue_btw": round(revenue_btw, 2),
            "expenses_ex_btw": round(expenses_ex_btw, 2),
            "expenses_btw": round(expenses_btw, 2),
            "btw_to_pay": round(revenue_btw - expenses_btw, 2),
        })

    total_revenue = sum(q["revenue_ex_btw"] for q in quarters)
    total_expenses = sum(q["expenses_ex_btw"] for q in quarters)
    total_btw = sum(q["btw_to_pay"] for q in quarters)
    total_profit = round(total_revenue - total_expenses, 2)

    # ── Inputs for the conservative income-tax reserve ────────────────────────
    # Depreciation (same rule as the annual report).
    investments = supabase.table("investments").select("*").eq("user_id", user_id).execute()
    total_depreciation, depreciation_items = annual_depreciation(investments.data or [], year)

    # Hours → urencriterium (manual entries + invoice-derived, mirrors /hours).
    year_start, year_end = f"{year}-01-01", f"{year}-12-31"
    manual_hrs = supabase.table("hours").select("hours").eq("user_id", user_id)\
        .gte("date", year_start).lte("date", year_end).execute()
    manual_hours = sum(float(h.get("hours") or 0) for h in (manual_hrs.data or []))
    invoice_hours, _ = _calc_invoice_hours(user_id, year_start, year_end)
    total_hours = round(manual_hours + invoice_hours, 2)
    urencriterium_met = total_hours >= URENCRITERIUM_HOURS

    # Deductible business-km allowance (0 until the km table is populated).
    km_totals = year_km_total(user_id, year)

    tax_reserve = estimate_income_tax_reserve(
        total_profit=total_profit,
        total_depreciation=total_depreciation,
        km_deduction=km_totals["km_deduction_eur"],
        urencriterium_met=urencriterium_met,
        year=year,
    )

    return {
        "year": year,
        "quarters": quarters,
        "total_revenue_ex_btw": round(total_revenue, 2),
        "total_expenses_ex_btw": round(total_expenses, 2),
        "total_btw_to_pay": round(total_btw, 2),
        "net_profit_indicative": total_profit,
        "total_depreciation": total_depreciation,
        "depreciation_items": depreciation_items,
        "total_hours": total_hours,
        "urencriterium_met": urencriterium_met,
        "total_business_km": km_totals["total_business_km"],
        "km_deduction_eur": km_totals["km_deduction_eur"],
        "tax_reserve": tax_reserve,
    }
    