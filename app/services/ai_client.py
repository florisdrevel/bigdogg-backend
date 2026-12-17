"""Shared Anthropic client and the off-loop wrapper every Claude call uses.

The SDK is synchronous, so calls run in the threadpool to keep the event
loop free for other requests. Calls for one user are serialized and the
quota is re-checked under that user's lock: without it, parallel requests
could all pass the quota gate before any of them records its usage.
"""
from __future__ import annotations

import threading

from anthropic import Anthropic
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services.ai_quota import record_ai_usage, require_ai_quota
from app.services.keyed_lock import keyed_lock

CLIENT_TIMEOUT = 60.0
CLIENT_MAX_RETRIES = 1
# Whole-statement extraction (max_tokens=16000) can legitimately run for
# minutes; it keeps the SDK's previous default ceiling.
LONG_TIMEOUT = 600.0

_client: Anthropic | None = None
_client_lock = threading.Lock()


def get_client() -> Anthropic:
    global _client
    with _client_lock:
        if _client is None:
            _client = Anthropic(
                api_key=settings.anthropic_api_key,
                timeout=CLIENT_TIMEOUT,
                max_retries=CLIENT_MAX_RETRIES,
            )
        return _client


async def create_message(user_id: str, endpoint: str, *, trial: bool = False, **kwargs):
    """messages.create off the event loop, with usage recorded on success.
    `trial` must match the tier the caller's quota gate used."""
    def call():
        message = get_client().messages.create(**kwargs)
        record_ai_usage(user_id, endpoint, message)
        return message

    if not user_id:
        return await run_in_threadpool(call)
    async with keyed_lock(f"ai:{user_id}"):
        require_ai_quota(user_id, endpoint, trial=trial)
        return await run_in_threadpool(call)
