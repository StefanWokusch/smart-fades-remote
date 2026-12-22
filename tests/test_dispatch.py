"""Local queue tests without a Music Assistant installation."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smart_fades.dispatch import PullQueue


class Dispatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        rows = [dict(provider_instance="local", item_id=i) for i in [1, 2, 1, 3]]
        self.queue = PullQueue(AsyncMock(return_value=rows))

    async def test_simultaneous_workers(self):
        jobs = await asyncio.gather(*(self.queue.claim() for _ in range(8)))
        self.assertEqual(len([j for j in jobs if j]), 3)
        self.assertEqual(set(jobs), {("local", 1), ("local", 2), ("local", 3), None})
        self.queue.fetch.assert_awaited_once()

    async def test_disconnect_and_retry(self):
        job = await self.queue.claim()
        self.queue.finish(job, retry=True)
        self.assertEqual(await self.queue.claim(), ("local", 2))
        self.assertEqual(await self.queue.claim(), ("local", 3))
        self.assertEqual(await self.queue.claim(), job)
        self.queue.refresh_at = 0
        self.assertIsNone(await self.queue.claim())

    async def test_retry_while_fetching(self):
        job = await self.queue.claim()
        await self.queue.claim()
        await self.queue.claim()
        self.queue.refresh_at = 0
        async def fetch():
            self.queue.finish(job, retry=True)
            return [dict(provider_instance="local", item_id=1)]
        self.queue.fetch = fetch
        self.assertEqual(await self.queue.claim(), job)
        self.assertIsNone(await self.queue.claim())

    async def test_decode_delay_increases_until_success(self):
        job = await self.queue.claim()
        await self.queue.claim()
        await self.queue.claim()
        for hours in (1, 6, 24, 24):
            delay = self.queue.decode_delay(job)
            self.assertEqual(delay, hours * 3600)
            self.queue.finish(job, delay=delay)
            self.queue.refresh_at = 0
            self.assertIsNone(await self.queue.claim())
            self.queue.deferred[job] = 0
            self.queue.refresh_at = 0
            self.assertEqual(await self.queue.claim(), job)
        self.queue.finish(job)
        self.assertNotIn(job, self.queue.decode_failures)

    async def test_backoff(self):
        job = await self.queue.claim()
        self.queue.finish(job, delay=3600)
        await self.queue.claim()
        await self.queue.claim()
        self.queue.refresh_at = 0
        self.assertIsNone(await self.queue.claim())
        self.queue.deferred[job] = 0
        self.queue.refresh_at = 0
        self.assertEqual(await self.queue.claim(), job)


if __name__ == "__main__":
    unittest.main()
