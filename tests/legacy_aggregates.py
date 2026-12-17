"""Pre-batching versions of the yearly and per-project aggregates, kept
verbatim as the reference the batched code is compared against."""
from app.constants.tax_rates import estimate_income_tax_reserve, URENCRITERIUM_HOURS
from app.routers.hours import _calc_invoice_hours
from app.routers.overview import get_quarter_dates
from app.routers.trips import year_km_total
from app.services.depreciation import annual_depreciation
from datetime import date

supabase = None
HOURS_PER_DAY = 9.0


def get_annual_overview(user_id, year: int = None):
    today = date.today()
    if year is None:
        year = today.year - 1 if today.month < 3 else today.year

    quarters = []
    for q in range(1, 5):
        start_date, end_date = get_quarter_dates(year, q)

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
        expenses_ex_btw = sum(float(e.get("amount_ex_btw") or 0) for e in expenses.data)
        expenses_btw = sum(float(e.get("btw_amount") or 0) for e in expenses.data)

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


def get_year_data(user_id: str, year: int):
    quarters = []
    for q in range(1, 5):
        if q == 1:
            start, end = f"{year}-01-01", f"{year}-03-31"
        elif q == 2:
            start, end = f"{year}-04-01", f"{year}-06-30"
        elif q == 3:
            start, end = f"{year}-07-01", f"{year}-09-30"
        else:
            start, end = f"{year}-10-01", f"{year}-12-31"

        invoices = supabase.table("invoices")\
            .select("subtotal_ex_btw, btw_amount, total_incl_btw, status")\
            .eq("user_id", user_id)\
            .gte("invoice_date", start)\
            .lte("invoice_date", end)\
            .neq("status", "draft")\
            .execute()

        expenses = supabase.table("expenses")\
            .select("amount_ex_btw, btw_amount, category")\
            .eq("user_id", user_id)\
            .gte("expense_date", start)\
            .lte("expense_date", end)\
            .execute()

        rev_ex = round(sum(float(i["subtotal_ex_btw"] or 0) for i in invoices.data), 2)
        rev_btw = round(sum(float(i["btw_amount"] or 0) for i in invoices.data), 2)
        exp_ex = round(sum(float(e["amount_ex_btw"] or 0) for e in expenses.data), 2)
        exp_btw = round(sum(float(e["btw_amount"] or 0) for e in expenses.data), 2)

        quarters.append({
            "quarter": q,
            "revenue_ex_btw": rev_ex,
            "revenue_btw": rev_btw,
            "expenses_ex_btw": exp_ex,
            "expenses_btw": exp_btw,
            "profit": round(rev_ex - exp_ex, 2),
            "btw_to_pay": round(rev_btw - exp_btw, 2),
            "invoice_count": len(invoices.data),
        })

    all_expenses = supabase.table("expenses")\
        .select("amount_ex_btw, category")\
        .eq("user_id", user_id)\
        .gte("expense_date", f"{year}-01-01")\
        .lte("expense_date", f"{year}-12-31")\
        .execute()

    category_totals = {}
    for exp in all_expenses.data:
        cat = exp.get('category', 'general')
        category_totals[cat] = category_totals.get(cat, 0) + float(exp['amount_ex_btw'] or 0)

    total_rev = sum(q['revenue_ex_btw'] for q in quarters)
    total_exp = sum(q['expenses_ex_btw'] for q in quarters)
    total_btw = sum(q['btw_to_pay'] for q in quarters)
    total_profit = round(total_rev - total_exp, 2)

    # ── Hours: manual + invoice-derived ──────────────────────────────────────
    manual_hrs_result = supabase.table("hours").select("hours")\
        .eq("user_id", user_id)\
        .gte("date", f"{year}-01-01")\
        .lte("date", f"{year}-12-31")\
        .execute()
    manual_hours = round(sum(float(h["hours"]) for h in (manual_hrs_result.data or [])), 2)

    inv_ids_result = supabase.table("invoices").select("id")\
        .eq("user_id", user_id).neq("status", "draft")\
        .gte("invoice_date", f"{year}-01-01")\
        .lte("invoice_date", f"{year}-12-31").execute()
    inv_ids = [i["id"] for i in (inv_ids_result.data or [])]
    invoice_hours = 0.0
    if inv_ids:
        try:
            line_rows = (supabase.table("invoice_lines")
                         .select("quantity, unit, description, unit_price_ex_btw, product_id")
                         .in_("invoice_id", inv_ids).execute().data) or []
        except Exception:
            line_rows = (supabase.table("invoice_lines")
                         .select("quantity, unit, description, unit_price_ex_btw")
                         .in_("invoice_id", inv_ids).execute().data) or []

        # Resolve unit per line in the same order as /api/v1/hours:
        # product_id → description → unit_price (unique day/hour) → line.unit.
        product_unit_by_id: dict = {}
        product_unit_by_name: dict = {}
        price_units: dict = {}
        try:
            prod = supabase.table("products")\
                .select("id, name, unit, unit_price").eq("user_id", user_id).execute()
            for p in (prod.data or []):
                pid = (p.get("id") or "").strip()
                name = (p.get("name") or "").strip().lower()
                u = (p.get("unit") or "").strip().lower()
                if not u:
                    continue
                if pid:
                    product_unit_by_id[pid] = u
                if name:
                    product_unit_by_name[name] = u
                try:
                    pr = round(float(p.get("unit_price") or 0), 2)
                except (TypeError, ValueError):
                    pr = 0.0
                if pr > 0:
                    price_units.setdefault(pr, set()).add(u)
        except Exception as e:
            print(f"[annual_report] product unit map load failed: {e}")
        product_unit_by_price: dict = {}
        for pr, units in price_units.items():
            if len(units) == 1:
                u = next(iter(units))
                if u in ("day", "hour"):
                    product_unit_by_price[pr] = u

        for line in line_rows:
            qty = float(line.get("quantity", 0) or 0)
            description = (line.get("description") or "")
            product_id = line.get("product_id")
            unit = None
            if product_id and product_id in product_unit_by_id:
                unit = product_unit_by_id[product_id]
            if unit is None and product_unit_by_name:
                desc_lower = description.lower().strip()
                if desc_lower in product_unit_by_name:
                    unit = product_unit_by_name[desc_lower]
                else:
                    for name in sorted(product_unit_by_name.keys(), key=len, reverse=True):
                        if name and name in desc_lower:
                            unit = product_unit_by_name[name]
                            break
            if unit is None and product_unit_by_price:
                try:
                    lp = round(float(line.get("unit_price_ex_btw") or 0), 2)
                except (TypeError, ValueError):
                    lp = 0.0
                if lp in product_unit_by_price:
                    unit = product_unit_by_price[lp]
            if unit is None:
                unit = (line.get("unit") or "fixed").lower()
            if unit == "day":
                invoice_hours += qty * 9.0
            elif unit == "hour":
                invoice_hours += qty
    invoice_hours = round(invoice_hours, 2)
    total_hours = round(manual_hours + invoice_hours, 2)

    # ── Depreciation ──────────────────────────────────────────────────────────
    investments = supabase.table("investments").select("*")\
        .eq("user_id", user_id).execute()
    total_depreciation, depreciation_items = annual_depreciation(investments.data or [], year)

    # ── Kilometerregistratie — deductible business-km allowance ───────────────
    km_totals = year_km_total(user_id, year)
    km_deduction = km_totals["km_deduction_eur"]

    # ── Conservative income-tax reserve ("Reserveer voor de belasting") ───────
    urencriterium_met = total_hours >= URENCRITERIUM_HOURS
    tax_reserve = estimate_income_tax_reserve(
        total_profit=total_profit,
        total_depreciation=total_depreciation,
        km_deduction=km_deduction,
        urencriterium_met=urencriterium_met,
        year=year,
    )

    return {
        "year": year,
        "quarters": quarters,
        "total_revenue": round(total_rev, 2),
        "total_expenses": round(total_exp, 2),
        "total_btw": round(total_btw, 2),
        "total_profit": total_profit,
        "category_totals": category_totals,
        "invoice_count": sum(q['invoice_count'] for q in quarters),
        "total_hours": total_hours,
        "manual_hours": manual_hours,
        "invoice_hours": invoice_hours,
        "total_depreciation": total_depreciation,
        "depreciation_items": depreciation_items,
        "total_business_km": km_totals["total_business_km"],
        "km_rate": km_totals["km_rate"],
        "km_deduction_eur": km_deduction,
        "tax_reserve": tax_reserve,
    }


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


def get_projects(user_id):
    try:
        result = supabase.table("projects").select("*")\
            .eq("user_id", user_id)\
            .order("created_at", desc=True)\
            .execute()
        projects = result.data or []

        for proj in projects:
            pid = proj["id"]

            inv = supabase.table("invoices")\
                .select("subtotal_ex_btw, status")\
                .eq("user_id", user_id)\
                .eq("project_id", pid)\
                .neq("status", "draft")\
                .execute()
            proj["invoice_count"] = len(inv.data or [])
            proj["total_revenue"] = round(sum(float(i["subtotal_ex_btw"] or 0) for i in (inv.data or [])), 2)

            exp = supabase.table("expenses")\
                .select("amount_ex_btw")\
                .eq("user_id", user_id)\
                .eq("project_id", pid)\
                .execute()
            proj["expense_count"] = len(exp.data or [])
            proj["total_expenses"] = round(sum(float(e["amount_ex_btw"] or 0) for e in (exp.data or [])), 2)
            proj["profit"] = round(proj["total_revenue"] - proj["total_expenses"], 2)

            hrs = supabase.table("hours")\
                .select("hours")\
                .eq("user_id", user_id)\
                .eq("project_id", pid)\
                .execute()
            manual_hours = round(sum(float(h["hours"]) for h in (hrs.data or [])), 2)
            invoice_hours = _calc_invoice_hours_for_project(pid, user_id)

            proj["total_hours"] = round(manual_hours + invoice_hours, 2)
            proj["manual_hours"] = manual_hours
            proj["invoice_hours"] = invoice_hours

        return {"projects": projects}
    except Exception:
        raise
