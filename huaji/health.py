import time
from collections import deque
from datetime import datetime

from aiohttp import web

from . import REVISION, VERSION
from .services import TZ


class Health:
    def __init__(self, runtime, platform):
        self.runtime = runtime
        self.platform = platform
        self.started = time.time()
        self.last_inbound = None
        self.last_receipt = None
        self.last_command_error = None
        self.sockets = {}
        self.reconnects = deque(maxlen=3)
        self.previous = None

    def _connected(self, platform_id, now):
        adapter = self.platform(platform_id) if self.platform else None
        if not adapter or adapter.meta().name != "qq_official":
            return False
        client = adapter.client
        if getattr(client, "is_shutting_down", False):
            return False
        # AstrBot 4.29.4 registers sockets before QQ authenticates the session.
        active = getattr(client, "_active_websockets", ())
        live = []
        for ws in active:
            conn = getattr(ws, "_conn", None)
            session = getattr(ws, "_session", {})
            if conn is not None and not conn.closed and session.get("session_id"):
                live.append(ws)
        if not live:
            return False
        if len(live) < live[0]._session.get("shards", {}).get("shard_count", 1):
            return False
        current = {id(ws): ws for ws in live}
        if (
            platform_id in self.sockets
            and self.sockets[platform_id].keys() != current.keys()
        ):
            self.reconnects.append(now)
        self.sockets[platform_id] = current
        return True

    def report(self, now):
        bot = self.runtime
        platforms = {s.split(":", 1)[0] for s in bot.config.get("allowed_sessions", [])}
        problems = []
        if not platforms or not all(self._connected(p, now) for p in platforms):
            problems.append("qq_offline")
        if len(self.reconnects) == 3 and now - self.reconnects[0] <= 180:
            problems.append("qq_reconnecting")
        if now - (self.last_inbound or self.started) > 8 * 3600:
            problems.append("qq_silent")
        if self.last_command_error and now - self.last_command_error < 300:
            problems.append("command_failed")
        if any(task.done() for task in bot.tasks):
            problems.append("worker_stopped")
        overdue, failed = bot.store.delivery_alarms(now)
        if overdue:
            problems.append("queue_overdue")
        if failed:
            problems.append("delivery_failed")
        if bot.summary_failures(datetime.fromtimestamp(now, TZ)):
            problems.append("summary_failed")
        return {
            "version": VERSION,
            "revision": REVISION,
            "problems": problems,
            "last_inbound": self.last_inbound,
            "last_receipt": self.last_receipt,
        }

    async def handle(self, request):
        report = self.report(time.time())
        problems = report["problems"]
        if problems != self.previous:
            if problems or self.previous:
                self.runtime.log(
                    "HuaJi health: " + (", ".join(problems) or "recovered")
                )
            self.previous = problems
        return web.json_response(
            report,
            status=503 if problems else 200,
            headers={"Cache-Control": "no-store"},
        )
