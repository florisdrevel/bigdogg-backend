INVOICE_FONTS = {
    "Helvetica": {
        "regular": "Helvetica",
        "bold": "Helvetica-Bold",
        "italic": "Helvetica-Oblique",
        "bold_italic": "Helvetica-BoldOblique",
    },
    "Times-Roman": {
        "regular": "Times-Roman",
        "bold": "Times-Bold",
        "italic": "Times-Italic",
        "bold_italic": "Times-BoldItalic",
    },
    "Courier": {
        "regular": "Courier",
        "bold": "Courier-Bold",
        "italic": "Courier-Oblique",
        "bold_italic": "Courier-BoldOblique",
    },
}

DEFAULT_INVOICE_FONT = "Helvetica"


def normalize_invoice_font(value):
    """Return the canonical family name for `value`, or None if unknown."""
    if value is None:
        return None
    key = str(value).strip().lower()
    for name in INVOICE_FONTS:
        if name.lower() == key:
            return name
    return None


def invoice_fonts(profile):
    """Font variants for a profile's invoice_font, defaulting to Helvetica."""
    family = normalize_invoice_font((profile or {}).get("invoice_font")) or DEFAULT_INVOICE_FONT
    return INVOICE_FONTS[family]


def is_missing_column_error(exc, column):
    msg = str(exc).lower()
    return column in msg and ("column" in msg or "pgrst204" in msg or "schema cache" in msg)
