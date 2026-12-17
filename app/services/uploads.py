"""Bounded reads for multipart uploads and image type detection for logos."""
from __future__ import annotations

from fastapi import HTTPException, UploadFile

MB = 1024 * 1024
LOGO_MAX_BYTES = 5 * MB
DOCUMENT_MAX_BYTES = 25 * MB

_CHUNK = 1 * MB

LOGO_TYPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "png":  ("image/png",  ("png",)),
    "jpeg": ("image/jpeg", ("jpg", "jpeg")),
    "gif":  ("image/gif",  ("gif",)),
    "webp": ("image/webp", ("webp",)),
}


def _too_large(max_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"Bestand is te groot (maximaal {max_bytes // MB} MB).",
    )


async def read_capped(file: UploadFile, max_bytes: int) -> bytes:
    size = getattr(file, "size", None)
    if isinstance(size, int) and size > max_bytes:
        raise _too_large(max_bytes)
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise _too_large(max_bytes)
        chunks.append(chunk)
    return b"".join(chunks)


def sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def logo_type(data: bytes, filename: str | None) -> tuple[str, str] | None:
    """Return (extension, content_type) for an allowed logo image, or None."""
    name = (filename or "").lower()
    file_ext = name.rsplit(".", 1)[-1] if "." in name else ""
    kind = sniff_image(data)
    if kind is None:
        kind = next((k for k, (_, exts) in LOGO_TYPES.items() if file_ext in exts), None)
        if kind is None:
            return None
    content_type, exts = LOGO_TYPES[kind]
    ext = file_ext if file_ext in exts else exts[0]
    return ext, content_type
