from fastapi import APIRouter, HTTPException, Request, UploadFile, File
from pydantic import BaseModel, field_validator
from typing import Optional
from app.database import supabase
from app.services.invoice_font import normalize_invoice_font, is_missing_column_error, INVOICE_FONTS
from app.services.uploads import LOGO_MAX_BYTES, logo_type, read_capped
from app.services.logo_cache import forget_user_logos

router = APIRouter()

_logo_bucket_checked = False


def _ensure_logo_bucket() -> None:
    global _logo_bucket_checked
    if _logo_bucket_checked:
        return
    _logo_bucket_checked = True
    try:
        supabase.storage.create_bucket("logos", options={"public": True})
    except Exception:
        pass


class ProfileUpdate(BaseModel):
    business_name: Optional[str] = None
    full_name: Optional[str] = None
    address: Optional[str] = None
    postcode: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    kvk_number: Optional[str] = None
    btw_number: Optional[str] = None
    iban: Optional[str] = None
    # Optional override for the "Ten name van" line on invoice emails.
    # Falls back to business_name / full_name when blank.
    bank_account_name: Optional[str] = None
    # BIC/SWIFT — clients outside SEPA need this to make a transfer.
    bic: Optional[str] = None
    # Free-text footer appended to the invoice PDF, and a default message
    # prefilled into the send-invoice dialog. Both optional.
    invoice_footer: Optional[str] = None
    invoice_default_message: Optional[str] = None
    language: Optional[str] = None
    onboarding_complete: Optional[bool] = None
    # Hex strings like "#1B3A4B". Used as the line/header color and the
    # accent (totals row, OFFERTE/FACTUUR label) on PDF invoices/quotes.
    invoice_primary_color: Optional[str] = None
    invoice_accent_color: Optional[str] = None
    # PDF font family: one of the reportlab built-ins in INVOICE_FONTS.
    invoice_font: Optional[str] = None
    # Per-user default for whether outgoing invoice emails should include
    # the Stripe payment link. The per-send toggle in the send dialog
    # always wins; this is just the initial check state.
    default_exclude_payment_link: Optional[bool] = None
    # Optional starting number for a masked invoice series (e.g. 100001).
    # Null/0 keeps the plain sequential numbering.
    invoice_number_start: Optional[int] = None

    @field_validator("invoice_font")
    @classmethod
    def _validate_invoice_font(cls, v):
        if v is None:
            return v
        font = normalize_invoice_font(v)
        if font is None:
            raise ValueError(f"invoice_font must be one of: {', '.join(INVOICE_FONTS)}")
        return font


def get_user_id(request: Request) -> str:
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth_header:
        raise HTTPException(status_code=401, detail="Authorization header missing")
    try:
        token = auth_header.replace("Bearer ", "")
        user = supabase.auth.get_user(token)
        return user.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


@router.get("/")
async def get_profile(request: Request):
    user_id = get_user_id(request)
    try:
        response = supabase.table("user_profiles")\
            .select("*")\
            .eq("id", user_id)\
            .execute()
        if not response.data:
            return {"profile": None}
        return {"profile": response.data[0]}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/")
async def upsert_profile(profile: ProfileUpdate, request: Request):
    user_id = get_user_id(request)
    try:
        update_data = {k: v for k, v in profile.model_dump().items() if v is not None}
        update_data["id"] = user_id

        existing = supabase.table("user_profiles")\
            .select("id")\
            .eq("id", user_id)\
            .execute()

        def _write(data):
            if existing.data:
                return supabase.table("user_profiles")\
                    .update(data)\
                    .eq("id", user_id)\
                    .execute()
            return supabase.table("user_profiles")\
                .insert(data)\
                .execute()

        try:
            response = _write(update_data)
        except Exception as e:
            if "invoice_font" not in update_data or not is_missing_column_error(e, "invoice_font"):
                raise
            update_data.pop("invoice_font")
            response = _write(update_data)

        return {"profile": response.data[0]}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/logo")
async def upload_logo(request: Request, file: UploadFile = File(...)):
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth_header:
        raise HTTPException(status_code=401, detail="Authorization header missing")
    try:
        token = auth_header.replace("Bearer ", "")
        user = supabase.auth.get_user(token)
        user_id = user.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    file_bytes = await read_capped(file, LOGO_MAX_BYTES)
    detected = logo_type(file_bytes, file.filename)
    if detected is None:
        raise HTTPException(
            status_code=400,
            detail="Ongeldig bestandstype. Upload een PNG, JPG, WEBP of GIF.",
        )
    ext, content_type = detected
    try:
        _ensure_logo_bucket()
        path = f"{user_id}/logo.{ext}"
        forget_user_logos(user_id)
        # Remove old logo if exists
        try:
            supabase.storage.from_("logos").remove([path])
        except Exception:
            pass
        supabase.storage.from_("logos").upload(
            path, file_bytes,
            file_options={"content-type": content_type, "upsert": "true"}
        )
        forget_user_logos(user_id)
        public_url = supabase.storage.from_("logos").get_public_url(path)
        # Save to profile
        existing = supabase.table("user_profiles").select("id").eq("id", user_id).execute()
        if existing.data:
            supabase.table("user_profiles").update({"logo_url": public_url}).eq("id", user_id).execute()
        else:
            supabase.table("user_profiles").insert({"id": user_id, "logo_url": public_url}).execute()
        return {"success": True, "logo_url": public_url}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/logo")
async def remove_logo(request: Request):
    user_id = get_user_id(request)
    try:
        supabase.table("user_profiles").update({"logo_url": None}).eq("id", user_id).execute()
        forget_user_logos(user_id)
        return {"success": True, "logo_url": None}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
