"""Bearer-token -> user id, shared by the routers.

Every request used to verify its token with a blocking round trip to
Supabase Auth. Successful lookups are now kept for up to 60 seconds
(never past the token's own expiry), keyed by a hash of the token so
raw tokens are never held. Logout, password change and account deletion
evict their entries, so those flows still take effect immediately.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections import OrderedDict

from fastapi import HTTPException, Request

from app.database import supabase

TOKEN_CACHE_TTL_SECONDS = 60.0
_MAX_ENTRIES = 4096

_lock = threading.Lock()
_cache: "OrderedDict[str, tuple[float, str]]" = OrderedDict()


def _key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if exp is not None else None
    except Exception:
        return None


def user_id_for_token(token: str) -> str:
    key = _key(token)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            if hit[0] > now:
                _cache.move_to_end(key)
                return hit[1]
            del _cache[key]

    user_id = supabase.auth.get_user(token).user.id

    expires = now + TOKEN_CACHE_TTL_SECONDS
    exp = _token_exp(token)
    if exp is not None:
        expires = min(expires, exp)
    if user_id and expires > now:
        with _lock:
            _cache[key] = (expires, user_id)
            _cache.move_to_end(key)
            while len(_cache) > _MAX_ENTRIES:
                _cache.popitem(last=False)
    return user_id


def get_user_id(request: Request) -> str:
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth_header:
        raise HTTPException(status_code=401, detail="Authorization header missing")
    try:
        token = auth_header.replace("Bearer ", "")
        return user_id_for_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def forget_token(token: str) -> None:
    if not token:
        return
    with _lock:
        _cache.pop(_key(token), None)


def forget_user(user_id: str) -> None:
    if not user_id:
        return
    with _lock:
        for key in [k for k, (_, uid) in _cache.items() if uid == user_id]:
            del _cache[key]


def clear() -> None:
    with _lock:
        _cache.clear()
