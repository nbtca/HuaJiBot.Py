"""Bounded response reads and in-flight work shared by asynchronous callers."""

import asyncio
from collections import Counter


async def read_limited(response, limit, message="Response too large"):
    """Limit decompressed bytes even if the server omitted Content-Length."""
    content = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(content) + len(chunk) > limit:
            raise ValueError(message)
        content.extend(chunk)
    return bytes(content)


class SharedTasks:
    """Coalesce equal requests on one event loop, without caching completed results."""

    def __init__(self):
        self._active = {}
        self._waiters = Counter()

    def __len__(self):
        return len(self._active)

    async def run(self, key, load, *args, clone=None):
        """Share a load. For mutable results, only the last caller gets the original."""
        # No await between lookup and registration. A retry can replace a task
        # still unwinding after cancellation without inheriting its result.
        task = self._active.get(key)
        if task is None or task.done() or task.cancelling():
            task = asyncio.create_task(load(*args))
            self._active[key] = task
            task.add_done_callback(lambda done: self._done(key, done))
        self._waiters[task] += 1
        try:
            result = await asyncio.shield(task)
            return clone(result) if clone and self._waiters[task] > 1 else result
        finally:
            self._waiters[task] -= 1
            if not self._waiters[task]:
                if task.done():
                    del self._waiters[task]
                elif not task.cancelling():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    def _done(self, key, task):
        if not self._waiters[task]:
            del self._waiters[task]
        if self._active.get(key) is task:
            del self._active[key]
        if not task.cancelled():
            task.exception()  # Observe failures even if all waiters left.

    async def cancel_all(self):
        # Include cancelled tasks still unwinding after a retry took their key.
        pending = tuple(self._waiters)
        for task in pending:
            if not task.cancelling():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def finish_write(func, *args):
    """Keep a background file write's resources alive until its thread exits."""
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise
