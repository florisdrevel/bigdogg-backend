"""Short-lived in-process cache of logo bytes for invoice and quote PDFs.

Logos live at a stable public URL that only changes through the profile
logo endpoints, which call `forget_user_logos`. A fetch that started
before such a call never stores its (possibly old) bytes.
"""
from __future__ import annotations

import threading
import time
import urllib.request
from collections import OrderedDict

LOGO_TTL_SECONDS = 300.0
FETCH_TIMEOUT_SECONDS = 5
_MAX_ENTRIES = 128
_MAX_TOTAL_BYTES = 32 * 1024 * 1024

_lock = threading.Lock()
_cache: "OrderedDict[str, tuple[float, bytes]]" = OrderedDict()
_total_bytes = 0
_generation = 0


def _drop(url: str) -> None:
    global _total_bytes
    entry = _cache.pop(url, None)
    if entry is not None:
        _total_bytes -= len(entry[1])


def fetch_logo_bytes(url: str) -> bytes:
    global _total_bytes
    now = time.monotonic()
    with _lock:
        entry = _cache.get(url)
        if entry is not None:
            if entry[0] > now:
                _cache.move_to_end(url)
                return entry[1]
            _drop(url)
        generation = _generation

    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
        data = resp.read()

    with _lock:
        if generation == _generation and len(data) <= _MAX_TOTAL_BYTES:
            _drop(url)
            _cache[url] = (time.monotonic() + LOGO_TTL_SECONDS, data)
            _total_bytes += len(data)
            while _cache and (len(_cache) > _MAX_ENTRIES or _total_bytes > _MAX_TOTAL_BYTES):
                _drop(next(iter(_cache)))
    return data


def forget_user_logos(user_id: str) -> None:
    global _generation
    if not user_id:
        return
    marker = f"/{user_id}/"
    with _lock:
        _generation += 1
        for url in [u for u in _cache if marker in u]:
            _drop(url)


def clear() -> None:
    global _generation, _total_bytes
    with _lock:
        _generation += 1
        _cache.clear()
        _total_bytes = 0
