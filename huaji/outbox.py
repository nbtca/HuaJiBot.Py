"""Persistent notification admission and single-consumer delivery."""

import asyncio
import time
from contextlib import suppress


class Outbox:
    def __init__(self, store, allowed, deliver, log):
        self.store = store
        self.allowed = allowed
        self.deliver = deliver
        self.log = log
        self._changed = asyncio.Event()
        self.store.on_enqueue = self._changed.set
        self._consumer = asyncio.Lock()

    def enqueue(
        self,
        key,
        origin,
        text,
        due=None,
        payload=None,
        *,
        updates=None,
        retain_key=True,
    ):
        if not self.allowed(origin):
            return False
        if not isinstance(text, str) or not text.strip() or len(text) > 60000:
            raise ValueError("Invalid notification text size")
        # Duplicates count as accepted, without changing content or retry deadlines.
        self.store.accept(
            key,
            origin,
            text,
            time.time() if due is None else due,
            payload,
            updates=updates,
            retain_key=retain_key,
        )
        return True

    async def once(self):
        # The worker and an explicit drain must never send the same pending row.
        async with self._consumer:
            item = self.store.next_delivery()
            if item is None:
                return False
            key, origin, text, attempts, payload = item
            try:
                async with asyncio.timeout(45):
                    status = await self.deliver(key, origin, text, payload)
                self.store.finish(key, status)
            except Exception as exc:
                self.store.retry(key, attempts + 1)
                self.log(
                    f"Notification failed ({attempts + 1}/3): {type(exc).__name__}"
                )
            return True

    async def run(self):
        while True:
            try:
                # Clear before reading the DB. An arrival during a send or before
                # wait() will still wake us, including an earlier scheduled item.
                self._changed.clear()
                if await self.once():
                    continue
                due = self.store.next_due()
                # All in-process writers signal on commit. Only a pending deadline
                # needs a periodic recheck for clock changes or resume.
                delay = None if due is None else min(60, max(0, due - time.time()))
            except Exception as exc:
                self.log(f"Delivery worker error: {type(exc).__name__}")
                delay = 2
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._changed.wait()
