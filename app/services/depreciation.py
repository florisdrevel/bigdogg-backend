"""Dutch depreciation (afschrijving) rules shared by investments, overview
and the annual report.

Business assets costing more than EUR 450 ex VAT must be depreciated;
the default is linear over 5 years.
"""
from typing import Optional

DEPRECIATION_THRESHOLD = 450.0
DEFAULT_DEPRECIATION_YEARS = 5

_ASSET_CATEGORIES = {
    "equipment", "materials", "office", "software", "vehicle", "tools",
    "hardware", "furniture",
}
_NON_ASSET_CATEGORIES = {"travel", "food"}
_ASSET_KEYWORDS = (
    "laptop", "computer", "macbook", "imac", "pc", "monitor", "beeldscherm",
    "printer", "camera", "telefoon", "phone", "iphone", "smartphone", "tablet",
    "ipad", "hardware", "server", "apparatuur", "equipment", "meubel",
    "furniture", "bureau", "desk", "stoel", "chair", "kast", "machine",
    "gereedschap", "tools", "tool", "boormachine", "auto", "car", "bus",
    "busje", "fiets", "bike", "scooter", "vehicle", "voertuig", "licentie",
    "license", "licence",
)


def annual_depreciation(investments: list, year: int) -> tuple:
    """Total + per-investment depreciation lines for `year` (linear)."""
    total = 0.0
    items = []
    for inv in investments or []:
        dep_years = inv.get("depreciation_years", DEFAULT_DEPRECIATION_YEARS) or DEFAULT_DEPRECIATION_YEARS
        purchase_year = int((inv.get("purchase_date") or f"{year}-01-01")[:4])
        if purchase_year <= year < purchase_year + dep_years:
            annual_dep = round(float(inv.get("amount", 0)) / dep_years, 2)
            total += annual_dep
            items.append({
                "description": inv.get("description", ""),
                "amount": annual_dep,
                "purchase_date": inv.get("purchase_date", ""),
            })
    return round(total, 2), items


def suggest_investment(
    amount_ex_btw: float,
    category: Optional[str] = None,
    description: Optional[str] = None,
) -> bool:
    """True when a scanned/imported receipt plausibly is a business asset
    that must be depreciated rather than expensed directly."""
    try:
        amount = float(amount_ex_btw or 0)
    except (TypeError, ValueError):
        return False
    if amount <= DEPRECIATION_THRESHOLD:
        return False
    cat = (category or "").strip().lower()
    words = set(
        "".join(c if c.isalnum() else " " for c in (description or "").lower()).split()
    )
    if cat in _ASSET_CATEGORIES or any(k in words for k in _ASSET_KEYWORDS):
        return True
    return cat not in _NON_ASSET_CATEGORIES
