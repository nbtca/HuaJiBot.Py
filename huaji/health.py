import time
from collections import Counter, deque
from datetime import datetime, timedelta

from aiohttp import web

from . import REVISION, VERSION
from .configuration import SATURDAY_V3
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

    def _base(self, now):
        bot = self.runtime
        platforms = {s.split(":", 1)[0] for s in bot.config.get("allowed_sessions", [])}
        problems = []
        if not platforms or not all(self._connected(p, now) for p in platforms):
            problems.append("qq_offline")
        if any(task.done() for task in bot.tasks):
            problems.append("worker_stopped")
        tickets_api = "disabled"
        if bot.config.get("tickets_enabled") or bot.config.get("repair", {}).get(
            "reminder_enabled"
        ):
            tickets_api = (
                "v3"
                if bot.config.get("tickets_url", "").rstrip("/") == SATURDAY_V3
                else "custom"
            )
        return {
            "version": VERSION,
            "revision": REVISION,
            "tickets_api": tickets_api,
            "problems": problems,
        }

    async def ready(self, request):
        # Deployment readiness should not depend on a previous build's failed
        # notifications or a third-party feed's availability.
        report = self._base(time.time())
        running = {t.get_name() for t in self.runtime.tasks if not t.done()}
        if not {"huaji:delivery", "huaji:scheduler"} <= running:
            report["problems"].append("workers_not_ready")
        return web.json_response(
            report,
            status=503 if report["problems"] else 200,
            headers={"Cache-Control": "no-store"},
        )

    def _summaries(self, now):
        bot = self.runtime
        cfg = bot.summary.config
        sessions = set(cfg.get("sessions", ())) if cfg.get("enabled") else set()
        if not sessions:
            return {}
        current = {key for _, _, _, key, _ in bot.summary.jobs(now, bot.outbox)}
        result = {}
        for days in range(1, 8):
            day = now.date() - timedelta(days=days)
            prefix = f"summary:{day}:"
            jobs = bot.store.namespace(prefix)
            counts = Counter()
            for origin in sessions:
                if not bot.allowed(origin) or origin + ":attempts" not in jobs:
                    continue
                key = prefix + origin
                state = bot.store.delivery_status(key)
                if state:
                    counts[state] += 1
                elif jobs.get(origin + ":done"):
                    accepted = bot.store.get("accepted:" + key)
                    counts["expired" if accepted else "skipped"] += 1
                elif key in current and origin in bot.summary.busy:
                    counts["generating"] += 1
                elif key in current and jobs.get(origin + ":retry"):
                    counts["retrying"] += 1
                elif jobs.get(origin + ":retry") == 0 or jobs.get(
                    origin + ":attempts"
                ) == cfg.get("max_retries", 3):
                    counts["generation_failed"] += 1
                else:
                    counts["unfinished"] += 1
            if counts:
                result[str(day)] = dict(counts)
        return result

    def report(self, now):
        bot = self.runtime
        report = self._base(now)
        problems = report["problems"]
        if len(self.reconnects) == 3 and now - self.reconnects[0] <= 180:
            problems.append("qq_reconnecting")
        if now - (self.last_inbound or self.started) > 8 * 3600:
            problems.append("qq_silent")
        if self.last_command_error and now - self.last_command_error < 300:
            problems.append("command_failed")
        upstreams = {"documents": bot.documents.source.report()}
        for name, client in [
            ("github", bot.github_client),
            ("nsq", bot.nsq_consumer),
            *((f"minecraft_{i}", c) for i, c in enumerate(bot.bridges)),
        ]:
            if client is None:
                continue
            if name != "nsq" and (client.socket is None or client.socket.closed):
                # A full queue can pause the consumer inside its receive callback.
                client.status.disconnected(now)
            upstreams[name] = client.status.report(now)
            since = upstreams[name]["unstable_since"]
            if since is not None and now - since >= 180:
                problems.append(f"{name}_offline")
        if bot.config.get("calendar_enabled"):
            last = bot.calendar.last_success_at
            upstreams["calendar"] = {
                "last_success": last,
                "last_failure": bot.calendar.last_failure_at,
            }
            if now - (last or self.started) > 600:
                problems.append("calendar_stale")
        deferred = bot.store.deferred_count()
        if deferred:
            problems.append("github_deferred")
        overdue, failed = bot.store.delivery_alarms(now)
        if overdue:
            problems.append("queue_overdue")
        if failed:
            problems.append("delivery_failed")
        local_time = datetime.fromtimestamp(now, TZ)
        if bot.summary_failures(local_time):
            problems.append("summary_failed")
        return {
            **report,
            "summaries": self._summaries(local_time),
            "news_ranking": bot.store.get("juya:ranking") if bot.news else None,
            "upstreams": upstreams,
            "deferred_github": deferred,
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
