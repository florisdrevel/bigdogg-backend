"""Invoice → paid transition + the "invoice paid" notification.

Shared by the Stripe webhook, the manual status endpoints and manual bank
links so every path notifies through one function. The transition is a
conditional UPDATE, so only the request that actually flips the row gets
data back — concurrent or repeated paths never notify twice.
"""
from typing import Iterable, Optional

from app.database import supabase
from app.routers.notifications import create_notification, user_language

PAYABLE_STATUSES = ("sent", "overdue")


def transition_to_paid(
    invoice_id: str,
    user_id: Optional[str] = None,
    from_statuses: Optional[Iterable[str]] = PAYABLE_STATUSES,
) -> bool:
    """Flip the invoice to paid. Returns True only if this call moved it
    there from one of `from_statuses` (any non-paid status when None)."""
    if not invoice_id:
        return False
    try:
        q = supabase.table("invoices").update({"status": "paid"}).eq("id", invoice_id)
        if user_id:
            q = q.eq("user_id", user_id)
        q = q.in_("status", list(from_statuses)) if from_statuses else q.neq("status", "paid")
        return bool(q.execute().data)
    except Exception as e:
        print(f"[invoice_paid] transition failed: {e}")
        return False


def notify_invoice_paid(invoice_id: str) -> None:
    """In-app + push notification. Best-effort, never raises."""
    try:
        result = supabase.table("invoices")\
            .select("user_id, invoice_number, total_incl_btw, client_name, clients(contact_name, company_name)")\
            .eq("id", invoice_id).limit(1).execute()
        if not result.data:
            return
        inv = result.data[0]
        uid = inv.get("user_id")
        num = inv.get("invoice_number") or ""
        total = float(inv.get("total_incl_btw") or 0)
        client = inv.get("clients") or {}
        is_nl = user_language(uid) == "nl"
        client_name = (client.get("company_name") or client.get("contact_name")
                       or inv.get("client_name") or ("Je klant" if is_nl else "Your client"))
        if is_nl:
            title = "Je bent betaald! 💰"
            body = f"{client_name} heeft factuur {num} betaald (€ {total:.2f})."
        else:
            title = "You got paid! 💰"
            body = f"{client_name} paid invoice {num} (€ {total:.2f})."
        create_notification(
            user_id=uid,
            notification_type="invoice_paid",
            title=title,
            body=body,
            data={"invoice_id": invoice_id, "invoice_number": num},
        )
    except Exception as e:
        print(f"[invoice_paid] notify skipped: {e}")


def mark_paid_and_notify(
    invoice_id: str,
    user_id: Optional[str] = None,
    from_statuses: Optional[Iterable[str]] = PAYABLE_STATUSES,
) -> bool:
    transitioned = transition_to_paid(invoice_id, user_id, from_statuses)
    if transitioned:
        notify_invoice_paid(invoice_id)
    return transitioned
