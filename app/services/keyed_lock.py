"""Per-key asyncio locks for read-then-write sections that now await
work in the threadpool. The single event loop used to make each request
run to completion; these keep that guarantee per key (usually a user)
while other users' requests proceed."""
from __future__ import annotations

import asyncio

_locks: dict[str, asyncio.Lock] = {}
_refs: dict[str, int] = {}


class keyed_lock:
    def __init__(self, key: str):
        self.key = key

    async def __aenter__(self):
        lock = _locks.get(self.key)
        if lock is None:
            lock = _locks[self.key] = asyncio.Lock()
        _refs[self.key] = _refs.get(self.key, 0) + 1
        try:
            await lock.acquire()
        except BaseException:
            self._drop_ref()
            raise
        return self

    async def __aexit__(self, *_exc):
        _locks[self.key].release()
        self._drop_ref()
        return False

    def _drop_ref(self):
        left = _refs.get(self.key, 1) - 1
        if left <= 0:
            _refs.pop(self.key, None)
            _locks.pop(self.key, None)
        else:
            _refs[self.key] = left
