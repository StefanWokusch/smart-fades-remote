"""Cache the official model before testing in an isolated network."""
import asyncio
import sys

sys.path.insert(0, "/lab")
import worker

asyncio.run(worker.analyzer())
