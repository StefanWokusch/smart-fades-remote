"""Pull queue for the local library. Only the server owns or commits a job."""
import asyncio
import time
from collections import deque


class PullQueue:
    """One event loop, one outstanding claim per track across all connections."""

    def __init__(self, fetch):
        self.fetch = fetch
        self.pending = deque()
        self.active = set()
        self.deferred = {}
        self.decode_failures = {}
        self.refresh_at = 0
        self.lock = asyncio.Lock()

    async def claim(self):
        async with self.lock:
            now = time.monotonic()
            if not self.pending and now >= self.refresh_at:
                self.refresh_at = now + 60
                self.deferred = {k: t for k, t in self.deferred.items() if t > now}
                tracks = await self.fetch()
                # A dropped connection can return a job while fetch is in progress.
                seen = self.active.union(self.pending, self.deferred)
                for row in tracks:
                    key = (row["provider_instance"], row["item_id"])
                    if key not in seen:
                        self.pending.append(key)
                        seen.add(key)
                self.decode_failures = {k: n for k, n in self.decode_failures.items() if k in seen}
            if not self.pending:
                return None
            key = self.pending.popleft()
            self.active.add(key)
            return key

    def decode_delay(self, key):
        # Limit repeat transfers of unreadable files while allowing repairs.
        hours = (1, 6, 24)
        index = min(self.decode_failures.get(key, 0), len(hours) - 1)
        self.decode_failures[key] = index + 1
        return hours[index] * 3600

    def finish(self, key, *, retry=False, delay=0):
        self.active.remove(key)
        if retry:
            # Put interrupted jobs at the tail. A repeatedly crashing job must
            # never prevent the rest of the library from progressing.
            self.pending.append(key)
        elif delay:
            self.deferred[key] = time.monotonic() + delay
        else:
            self.decode_failures.pop(key, None)
