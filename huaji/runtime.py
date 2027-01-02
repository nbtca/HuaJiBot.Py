"""Wire the AstrBot adapters to business services and own their lifecycle."""

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from weakref import WeakValueDictionary

from aiohttp import web

from . import minecraft
from .bindings import Bindings
from .business import (
    active_tickets,
    github_targets,
    repair_event,
    stalled,
    ticket_assignee,
    ticket_digest,
    timestamp,
)
from .document_source import DocumentSource
from .documents import Documents
from .github_bridge import GitHubPresentation, build_post, should_broadcast
from .health import Health
from .news import News
from .outbox import Outbox
from .repair_access import RepairAccess
from .routing import BINDINGS, expire, parse_command
from .scheduler import CalendarReminders, Scheduler
from .services import TZ
from .shared_io import finish_write
from .state import QueueFull, State
from .summaries import Summaries
from .ticket_card import render_tickets
from .transports import MQClient, NSQConsumer
from .webhooks import github_envelope, push_app

_DEFERRED_GITHUB = "github-deferred:"
_DEFERRED_LIMIT = 1000


class Runtime:
    def __init__(
        self,
        config,
        services,
        data_path,
        send,
        llm,
        log,
        send_media=None,
        send_receipt=None,
        recall=None,
        platform=None,
        news_fallback=None,
    ):
        self.config, self.services, self.log = config, services, log
        self.repairs = RepairAccess(config, services.http if services else None)
        self.send, self.send_media = send, send_media
        self.send_receipt, self.recall = send_receipt, recall
        self.tasks, self.bridges = [], []
        self.github_client = self.nsq_consumer = self.runner = None
        self._lifecycle = asyncio.Lock()
        self._shutdown = None
        self.health = Health(self, platform)
        self.observed = OrderedDict()
        self.last_prune = 0
        self._github_locks = WeakValueDictionary()
        self.card_directory = data_path / "github-cards"
        self.github_presentation = GitHubPresentation(
            services.http if services else None,
            config.get("github", {}),
            self.card_directory,
            log,
        )

        data_path.mkdir(parents=True, exist_ok=True)
        self.store = State(data_path / "huaji.db")
        self.outbox = Outbox(self.store, self.allowed, self._deliver, log)
        self.bindings = Bindings(self)
        self.minecraft = minecraft.MinecraftEvents(self.store, self.outbox)
        self.documents = Documents(
            DocumentSource(services.http if services else None, log)
        )
        self.summary = Summaries(
            self.store, lambda: self.config.get("summary", {}), llm, self.documents
        )
        self.calendar = CalendarReminders(config, services, self.enqueue, log)
        jobs = [
            self._documents_tick,
            self.calendar.tick,
            self.repair_tick,
            self._history_tick,
            self.minecraft.retry_recalls,
            self.retry_github,
        ]
        self.news = None
        if config.get("news", {}).get("enabled", True):
            try:
                self.news = News(self, config.get("news", {}), llm, news_fallback)
            except BaseException:
                self.store.close()
                raise
            jobs.append(self.news.tick)
        self.scheduler = Scheduler(jobs, log)

    def allowed(self, origin):
        return origin in self.config.get("allowed_sessions", ())

    async def start(self):
        async with self._lifecycle:
            if self._shutdown:
                raise RuntimeError("Runtime is closed")
            if self.tasks:
                return
            try:
                await self.start_http()
                self._start_workers()
            except BaseException:
                await self._stop()
                raise

    def _start_workers(self):
        for cfg in self.config.get("minecraft_clients", []):
            if cfg.get("enabled", True):
                receive = partial(self.minecraft_event, cfg)
                client = MQClient(self.services.http, cfg, receive, self.log)
                self.bridges.append(client)
                self._start_task(client.run(), "minecraft")
        github = self.config.get("github", {})
        if github.get("enabled") and github.get("address"):
            self.github_client = MQClient(
                self.services.http, github, self.github_mq_event, self.log
            )
            self._start_task(self.github_client.run(), "github")
        nsq = self.config.get("repair", {}).get("nsq", {})
        if nsq.get("enabled"):
            self.nsq_consumer = NSQConsumer(nsq, self.repair_event, self.log)
            self._start_task(self.nsq_consumer.run(), "nsq")
        self._start_task(self.delivery_loop(), "delivery")
        self._start_task(self.scheduler.run(), "scheduler")

    def _start_task(self, coroutine, name):
        task = asyncio.create_task(coroutine, name=f"huaji:{name}")
        self.tasks.append(task)
        task.add_done_callback(self._worker_done)

    def _worker_done(self, task):
        if self._shutdown is not None:
            return
        error = None if task.cancelled() else task.exception()
        reason = (
            "cancelled"
            if task.cancelled()
            else (type(error).__name__ if error else "returned")
        )
        self.log(f"{task.get_name()} stopped unexpectedly: {reason}")

    async def start_http(self):
        if self._shutdown:
            raise RuntimeError("Runtime is closed")
        cfg = self.config.get("push_api", {})
        if self.runner or not (
            cfg.get("enabled") or cfg.get("health_enabled") or self.repairs.enabled
        ):
            return
        app = push_app(cfg, self.enqueue, self.github_event, self.health.handle)
        if self.repairs.enabled:
            self.repairs.register(app)
        if cfg.get("health_enabled"):
            app.router.add_get("/readyz", self.health.ready)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", int(cfg.get("port", 6186))).start()
            if self._shutdown:
                raise RuntimeError("Runtime is closed")
        except BaseException:
            await runner.cleanup()
            raise
        self.runner = runner

    async def close(self):
        async with self._lifecycle:
            await self._stop()

    async def _stop(self):
        self.repairs.close()
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(self._cleanup(), name="huaji:shutdown")
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            # Never abandon the database or active connections on a cancelled reload.
            await asyncio.shield(self._shutdown)
            raise

    async def _cleanup(self):
        for task in self.tasks:
            task.cancel()
        try:
            if self.runner:
                await self.runner.cleanup()
        finally:
            self.runner = None
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.tasks.clear()
            self.bridges.clear()
            self.github_client = self.nsq_consumer = None
            self.store.close()

    def enqueue(self, key, origin, text, due=None, payload=None, *, updates=None):
        return self.outbox.enqueue(key, origin, text, due, payload, updates=updates)

    async def delivery_loop(self):
        await self.outbox.run()

    async def delivery_once(self):
        return await self.outbox.once()

    async def _deliver(self, key, origin, text, payload):
        if not self.allowed(origin):
            return "cancelled"
        if key.startswith("summary:"):
            cfg = self.config.get("summary", {})
            if (
                not cfg.get("enabled")
                or not cfg.get("scheduled")
                or origin not in cfg.get("sessions", ())
            ):
                return "cancelled"
        if key.startswith("news:") and (
            not self.news
            or not key.startswith("news:juya:")
            or not self.news.receives(origin)
        ):
            return "cancelled"

        payload = payload or {}
        if key.startswith("minecraft-recall:") and not payload.get("minecraft_recall"):
            raise ValueError("Missing recall token")
        if token := payload.get("minecraft_recall"):
            await self.minecraft.recall(token, origin, self.recall)
            return "sent"
        if token := payload.get("minecraft_join"):
            status = await self.minecraft.join(token, origin, text, self.send_receipt)
            if status:
                return status
        if self.send_media and (image := payload.get("image")):
            try:
                path = Path(image).resolve()
                if path.parent == self.card_directory.resolve() and path.is_file():
                    if (
                        await self.send_media(
                            origin, payload.get("caption", text), str(path)
                        )
                        is not False
                    ):
                        return "sent"
            except Exception as exc:
                self.log(f"Image delivery fallback: {type(exc).__name__}")
        if await self.send(origin, text) is False:
            raise ConnectionError("No platform for session")
        return "sent"

    async def github_event(self, kind, body, delivery="", *, from_mq=False):
        cfg = self.config.get("github", {})
        if not cfg.get("enabled") or not should_broadcast(kind, body):
            return
        if not delivery:
            delivery = hashlib.sha256(
                json.dumps([kind, body], sort_keys=True).encode()
            ).hexdigest()
        # MQ and HTTP can deliver the same event concurrently. Serialize only
        # matching IDs, then check the durable markers before doing network work.
        async with self._github_locks.setdefault(delivery, asyncio.Lock()):
            targets = [
                origin
                for origin in dict.fromkeys(github_targets(body, cfg))
                if self.allowed(origin)
                and not self.store.get(f"accepted:github:{delivery}:{origin}")
                and not self.store.get(f"{_DEFERRED_GITHUB}github:{delivery}:{origin}")
            ]
            if not targets:
                return
            post = build_post(kind, body)
            presentation = self.github_presentation
            if self.send_media:
                link, image = await asyncio.gather(
                    presentation.shorten(post.url), presentation.card(post)
                )
            else:
                link, image = await presentation.shorten(post.url), None
            text = link if image and link else post.text(link)
            payload = {"image": image} if image else None
            current = self.config.get("github", {})
            if not current.get("enabled"):
                return
            destinations = set(github_targets(body, current))
            deferred = {}
            for origin in targets:
                if origin not in destinations:
                    continue
                key = f"github:{delivery}:{origin}"
                try:
                    self.enqueue(key, origin, text, payload=payload)
                except QueueFull:
                    # HTTP can return 503. MQ cannot replay a frame, so persist
                    # the prepared notification and just enough data to recheck routing.
                    if not from_mq:
                        raise
                    repo = body["repository"]
                    deferred[_DEFERRED_GITHUB + key] = {
                        "repository": {
                            k: repo[k]
                            for k in ("full_name", "private", "visibility")
                            if k in repo
                        },
                        "origin": origin,
                        "text": text,
                        "payload": payload,
                    }
            if deferred:
                self.store.set_many(deferred)
                self.log(f"GitHub MQ deferred {len(deferred)} notification(s)")

    async def github_mq_event(self, value):
        if envelope := github_envelope(value):
            # Persist this frame for the original targets before pausing intake.
            await self.github_event(*envelope, from_mq=True)
            while self.store.deferred_count() >= _DEFERRED_LIMIT:
                await asyncio.sleep(2)

    async def retry_github(self, now):
        cfg = self.config.get("github", {})
        for key, entry in self.store.namespace(_DEFERRED_GITHUB).items():
            if not isinstance(entry, dict):
                self.log("Invalid deferred GitHub notification")
                continue
            origin = entry["origin"]
            if cfg.get("enabled") and origin in github_targets(entry, cfg):
                try:
                    self.enqueue(key, origin, entry["text"], payload=entry["payload"])
                except QueueFull:
                    break
            # A crash between acceptance and delete is safe: the queue owns
            # the original per-target deduplication marker.
            self.store.delete(_DEFERRED_GITHUB + key)

    async def repair_event(self, delivery, body):
        cfg = self.config.get("repair", {})
        if targets := cfg.get("event_sessions"):
            text = repair_event(body)
            for origin in targets:
                self.enqueue(f"repair:{delivery}:{origin}", origin, text)
        if origin := cfg.get("raw_session"):
            self.enqueue(
                f"repair-raw:{delivery}:{origin}",
                origin,
                json.dumps(body, ensure_ascii=False, indent=2),
            )

    event_key = staticmethod(minecraft.event_key)

    def disabled_events(self, rule):
        return self.minecraft.disabled_events(rule)

    async def minecraft_event(self, cfg, value):
        self.minecraft.receive(cfg, value)

    async def observe(
        self, origin, sender, name, text, message_id, observed_at, is_bot=False
    ):
        if is_bot or not self.allowed(origin):
            return
        self.health.last_inbound = time.time()
        summary = self.config.get("summary", {})
        record = summary.get("enabled") and origin in summary.get("sessions", ())
        # Keep IDs across opt-in changes so a replay from before opt-in cannot
        # enter a newly enabled group's history or be forwarded to a game server.
        if message_id:
            now = time.monotonic()
            expire(self.observed, now)
            key = (origin, message_id)
            if key in self.observed:
                return
            self.observed[key] = now
        parsed = parse_command(text)
        if parsed and parsed[0] in BINDINGS.values():
            return
        if record:
            self.store.record(
                origin,
                message_id
                or hashlib.sha256(
                    f"{observed_at}:{sender}:{text}".encode()
                ).hexdigest(),
                observed_at,
                name,
                text,
            )
        if not self.bridges:
            return
        if parsed and self.config.get("bridge_skip_commands", True):
            return
        if self.config.get("bridge_bindings", True):
            name = (
                self.store.game_id(
                    origin,
                    sender,
                    verified=self.config.get("bridge_binding_verify", True),
                )
                or name
            )
        await minecraft.forward(self.bridges, origin, sender, name, text, self.log)

    async def players(self, origin):
        clients = [c for c in self.bridges if minecraft.matching_group(c, origin)]
        targets = (
            self.config.get("minecraft_servers", [])
            if self.config.get("minecraft_enabled")
            else []
        )
        return await minecraft.query_players(clients, targets, self.services)

    async def tickets(self, since=None):
        async def fetch_json(url):
            # Never mix stale pages with a fresh offset or a consistency check.
            return json.loads(await self.services.fetch(url, ttl=0))

        return await active_tickets(
            fetch_json,
            self.config["tickets_url"],
            since,
            self.config.get("repair", {}).get("max_pages", 200),
        )

    async def ticket_reply(self, origin, reply_card=None):
        """Reply text for the 工单 command, or None after reply_card sent a card.

        reply_card(path) sends the rendered card as a reply. Returns "" outside
        repair.reminder_sessions.
        """
        if not self.config.get("tickets_enabled"):
            return "工单查询未启用。"
        if not self.repairs.tickets_allowed(origin):
            return ""
        try:
            tickets = await self.tickets()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Saturday may be down or malformed
            self.log(f"tickets failed: {type(exc).__name__}")
            return "维修系统暂时无法访问"
        if not tickets:
            return "没有进行中的工单"
        now = datetime.now(TZ)
        text = ticket_digest(f"【维修工单】进行中 {len(tickets)} 张", tickets, now)
        image = reply_card and await self.ticket_card(
            f"{len(tickets)} 张进行中", tickets, now
        )
        if not self.allowed(origin) or origin not in self.config.get("repair", {}).get(
            "reminder_sessions", []
        ):
            return ""
        if image:
            try:
                if await reply_card(image) is not False:
                    return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"Ticket card delivery fallback: {type(exc).__name__}")
        return text

    async def ticket_card(self, title, tickets, now):
        """Return the path of a rendered ticket card, or None when rendering fails."""
        path = self.card_directory / f"tickets-{now:%Y%m%d%H%M%S%f}-{len(tickets)}.png"
        try:
            urls = list(
                dict.fromkeys(
                    url for t in tickets if (url := ticket_assignee(t).get("avatar"))
                )
            )
            assets = self.github_presentation.assets
            images = await asyncio.gather(*(assets.avatar(url) for url in urls))
            await finish_write(
                render_tickets,
                path,
                title,
                tickets,
                now,
                self.config.get("repair", {}).get("threshold_days", {}),
                self.config.get("github", {}).get("font_path", ""),
                dict(zip(urls, images, strict=True)),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(f"Ticket card fallback: {type(exc).__name__}")
            return None
        return str(path)

    async def tick(self, now):
        await self.scheduler.tick(now)

    async def _documents_tick(self, now):
        cfg = self.config
        if cfg.get("allowed_sessions") and (
            cfg.get("ai_enabled", True)
            or cfg.get("ai_auto_reply_enabled")
            or cfg.get("summary", {}).get("enabled")
        ):
            await self.documents.refresh()

    async def _history_tick(self, now):
        self.repairs.prune()
        # A summary can await several models before it reads the next group's
        # rows. Pruning in parallel would truncate that group's selected day.
        await self.summary_tick(now)
        await self.prune_tick(now)

    async def prune_tick(self, now):
        if now.timestamp() - self.last_prune < 3600:
            return
        retention = max(1, int(self.config.get("summary", {}).get("retention_days", 7)))
        self.store.prune((now - timedelta(days=retention)).timestamp())
        if await asyncio.to_thread(self.card_directory.is_dir):
            await finish_write(self.github_presentation.prune, self.store.card_paths())
        self.last_prune = now.timestamp()

    async def repair_tick(self, now):
        cfg = self.config.get("repair", {})
        if (
            not cfg.get("reminder_enabled")
            or not cfg.get("since")
            or now.hour != cfg.get("hour", 12)
        ):
            return
        targets = [
            o
            for o in cfg.get("reminder_sessions", [])
            if self.allowed(o) and not self.store.get(f"repair-day:{now.date()}:{o}")
        ]
        if not targets:
            return
        tickets = stalled(
            await self.tickets(timestamp(cfg["since"])),
            now,
            cfg.get("threshold_days", {}),
        )
        title = f"{len(tickets)} 张工单卡住了"
        image = (
            await self.ticket_card(title, tickets, now)
            if tickets and self.send_media
            else None
        )
        if cfg != self.config.get("repair"):
            return
        text = (
            ticket_digest(f"【维修工单提醒】{title}", tickets, now) if tickets else None
        )
        for origin in targets:
            if not self.allowed(origin) or origin not in cfg["reminder_sessions"]:
                continue
            key = f"repair-day:{now.date()}:{origin}"
            if text:
                self.enqueue(
                    key,
                    origin,
                    text,
                    payload={"image": image} if image else None,
                    updates={key: True},
                )
            else:
                self.store.set(key, True)

    def summary_failures(self, now):
        return self.summary.failures(now, self.outbox)

    async def summary_tick(self, now):
        await self.summary.tick(now, self.outbox, self.log)
