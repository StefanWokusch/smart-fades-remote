"""One shared queue per pass. Workers take one file at a time."""
import asyncio
from collections import deque


async def dispatch(items, workers, process, unavailable):
    pending = deque(items)
    failed = []

    async def consume(worker):
        while pending:
            # There is no await between checking the queue and claiming the item.
            row = pending.popleft()
            try:
                await process(worker, row)
            except unavailable as exc:
                pending.appendleft(row)
                failed.append((worker, exc))
                return

    tasks = [asyncio.create_task(consume(worker)) for worker in workers]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    # A worker may have finished while the last worker was losing its connection.
    if pending and failed:
        active = [w for w in workers if all(w is not f[0] for f in failed)]
        if active:
            failed.extend(await dispatch(pending, active, process, unavailable))
    return failed
