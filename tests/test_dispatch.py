"""No network or Music Assistant installation required."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "smart_fades"))
from dispatch import dispatch


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_laptop_only(self):
        played = []

        async def process(worker, item):
            played.append((worker, item))

        self.assertFalse(await dispatch(range(3), ["laptop"], process, OSError))
        self.assertEqual(played, [("laptop", n) for n in range(3)])

    async def test_two_workers(self):
        seen = {"laptop": [], "ai": []}

        async def process(worker, item):
            await asyncio.sleep(0)
            seen[worker].append(item)

        self.assertFalse(await dispatch(range(16), list(seen), process, OSError))
        self.assertTrue(all(seen.values()))
        self.assertEqual(sorted(seen["laptop"] + seen["ai"]), list(range(16)))

    async def test_disconnect_after_queue_empty(self):
        done = []

        async def process(worker, item):
            if worker == "ai":
                await asyncio.sleep(0.01)
                raise ConnectionError
            await asyncio.sleep(0)
            done.append(item)

        failed = await dispatch(range(2), ["laptop", "ai"], process, OSError)
        self.assertEqual([w for w, _ in failed], ["ai"])
        self.assertEqual(done, [0, 1])

    async def test_all_offline(self):
        async def process(worker, item):
            raise TimeoutError

        failed = await dispatch(range(4), ["laptop", "ai"], process, (OSError, TimeoutError))
        self.assertEqual(len(failed), 2)

    async def test_unload(self):
        started = asyncio.Event()
        stopped = []

        async def process(worker, item):
            try:
                started.set()
                await asyncio.sleep(30)
            finally:
                stopped.append(worker)

        task = asyncio.create_task(dispatch(range(3), ["laptop", "ai"], process, OSError))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertCountEqual(stopped, ["laptop", "ai"])


if __name__ == "__main__":
    unittest.main()
