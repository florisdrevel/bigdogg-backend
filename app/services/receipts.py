"""Signed URLs for stored receipts.

Every receipt the backend has ever written lives at "<user_id>/<name>" in
the private `receipts` bucket (early rows hold the full public or signed
URL of that same path). Signing is refused for any path outside the
row owner's folder, so a stored value can never expose another tenant's
file through the service-role client.
"""
from typing import Optional

from app.database import supabase

SIGNED_URL_TTL = 3600


def receipt_storage_path(receipt_value: str) -> Optional[str]:
    if not receipt_value:
        return None
    if receipt_value.startswith("http"):
        marker = "/receipts/"
        idx = receipt_value.find(marker)
        if idx == -1:
            return None
        return receipt_value[idx + len(marker):]
    return receipt_value


def owns_receipt_path(path: str, owner_id: str) -> bool:
    return bool(owner_id) and path.startswith(f"{owner_id}/") and ".." not in path


def signed_receipt_url(receipt_value, owner_id: str):
    """Mint a short-lived signed URL for a receipt owned by `owner_id`.
    Returns None on any failure; callers fall back to the stored value."""
    path = receipt_storage_path(receipt_value)
    if not path:
        return None
    if not owns_receipt_path(path, owner_id):
        print(f"[receipts] refused to sign a path outside the owner's folder (owner {owner_id})")
        return None
    try:
        result = supabase.storage.from_("receipts").create_signed_url(path, SIGNED_URL_TTL)
        return result.get("signedURL") or result.get("signedUrl") or None
    except Exception as e:
        print(f"[receipts] signed URL failed for {path}: {e}")
        return None
