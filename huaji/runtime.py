"""Own lifecycle, scheduled jobs and durable delivery for the migrated plugins."""

import asyncio
import hashlib
import hmac
import json
import time
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web

from .business import (
    active_tickets,
    calendar_notifications,
    github_targets,
    repair_event,
    stalled,
    ticket_digest,
    timestamp,
)
from .github_bridge import GitHubPresentation, build_post, should_broadcast
from .health import Health
from .news import News
from .routing import parse_command
from .services import CALENDAR_REFRESH, TZ, expand_calendar, player_list
from .state import State
from .summaries import Summaries
from .ticket_card import render_tickets
from .transports import (
    EVENT_TYPES,
    MQClient,
    NSQConsumer,
    failure_kind,
    minecraft_message,
    packet,
)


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
    ):
        self.config, self.services, self.send, self.log = config, services, send, log
        data_path.mkdir(parents=True, exist_ok=True)
        self.store = State(data_path / "huaji.db")
        news = config.get("news", {})
        self.news = News(self, news, llm) if news.get("enabled", True) else None
        self.summary = Summaries(self.store, config.get("summary", {}), llm)
        self.tasks, self.bridges = [], []
        self.github_client = None
        self.runner = None
        self.observed = {}
        self.health = Health(self, platform)
        self.last_prune = 0
        self.scheduler_busy = asyncio.Lock()
        self.wake = asyncio.Event()
        self.send_media = send_media
        self.send_receipt, self.recall = send_receipt, recall
        self.card_directory = data_path / "github-cards"
        self.github_presentation = GitHubPresentation(
            services.http if services else None,
            config.get("github", {}),
            self.card_directory,
            log,
        )

    def allowed(self, origin):
        return origin in self.config.get("allowed_sessions", [])

    async def start(self):
        try:
            for cfg in self.config.get("minecraft_clients", []):
                if not cfg.get("enabled", True):
                    continue

                async def receive(value, cfg=cfg):
                    await self.minecraft_event(cfg, value)

                client = MQClient(self.services.http, cfg, receive, self.log)
                self.bridges.append(client)
                self.tasks.append(asyncio.create_task(client.run()))
            github = self.config.get("github", {})
            if github.get("enabled") and github.get("address"):
                client = MQClient(
                    self.services.http, github, self.github_mq_event, self.log
                )
                self.github_client = client
                self.tasks.append(asyncio.create_task(client.run()))
            nsq = self.config.get("repair", {}).get("nsq", {})
            if nsq.get("enabled"):
                self.tasks.append(
                    asyncio.create_task(
                        NSQConsumer(nsq, self.repair_event, self.log).run()
                    )
                )
            await self.start_http()
            self.tasks += [
                asyncio.create_task(self.delivery_loop()),
                asyncio.create_task(self.scheduler_loop()),
            ]
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.store.close()

    def enqueue(self, key, origin, text, due=None, payload=None):
        if not self.allowed(origin):
            return False
        if not isinstance(text, str) or not text.strip() or len(text) > 60000:
            raise ValueError("Invalid notification text size")
        self.store.bind(origin)
        # Freeze accepted content. Future polls must not mutate a pending/sent delivery.
        if self.store.get("accepted:" + key):
            return True
        self.store.enqueue_parts(key, origin, text, due or time.time(), payload)
        self.wake.set()
        return True

    async def delivery_once(self):
        item = self.store.next()
        if item is None:
            return False
        key, origin, text, attempts = item
        if not self.allowed(origin) or (
            key.startswith("news:juya:")
            and (not self.news or not self.news.receives(origin))
        ):
            self.store.finish(key, "cancelled")
            return True
        try:
            async with asyncio.timeout(45):
                payload = self.store.payload(key)
                if isinstance(payload, dict) and payload.get("minecraft_recall"):
                    token = payload["minecraft_recall"]
                    notice_key = "mc-notice:" + token
                    notice = self.store.get(notice_key, {})
                    remaining = list(notice.get("message_ids", []))
                    while remaining:
                        if self.recall is None:
                            raise RuntimeError("QQ recall adapter unavailable")
                        if await self.recall(origin, remaining[0]) is False:
                            raise ConnectionError("QQ recall rejected")
                        remaining.pop(0)
                        notice["message_ids"] = remaining
                        self.store.set(notice_key, notice)
                    self.store.delete(notice_key)
                    self.store.finish(key, "sent")
                    return True
                if isinstance(payload, dict) and payload.get("minecraft_join"):
                    notice_key = "mc-notice:" + payload["minecraft_join"]
                    notice = self.store.get(notice_key, {})
                    if not notice.get("active"):
                        self.store.finish(key, "cancelled")
                        return True
                    if self.send_receipt:
                        ids = await self.send_receipt(origin, text)
                        if (
                            not isinstance(ids, list)
                            or not ids
                            or any(not isinstance(x, str) or not x for x in ids)
                        ):
                            raise ValueError("Missing join-message receipt")
                        # A quit can arrive while QQ is sending the join notice.
                        notice = self.store.get(notice_key, notice)
                        notice["message_ids"] = ids
                        self.store.set(notice_key, notice)
                        self.store.finish(key, "sent")
                        return True
                image = payload.get("image") if isinstance(payload, dict) else None
                sent = False
                if image and self.send_media:
                    path = Path(image).resolve()
                    if path.parent == self.card_directory.resolve() and path.is_file():
                        try:
                            sent = (
                                await self.send_media(
                                    origin, payload.get("caption", text), str(path)
                                )
                                is not False
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.log(f"Image delivery fallback: {type(exc).__name__}")
                if not sent and await self.send(origin, text) is False:
                    raise ConnectionError("No platform for session")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.store.retry(key, attempts + 1)
            self.log(f"Notification failed ({attempts + 1}/3): {type(exc).__name__}")
        else:
            self.store.finish(key, "sent")
        return True

    async def delivery_loop(self):
        while True:
            try:
                if await self.delivery_once():
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"Delivery worker error: {type(exc).__name__}")
            # Scheduled items become due without an enqueue, so keep a polling bound.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 2)
            self.wake.clear()

    async def github_event(self, kind, body, delivery=""):
        cfg = self.config.get("github", {})
        if not cfg.get("enabled"):
            return
        if not should_broadcast(kind, body):
            return
        targets = list(
            dict.fromkeys(
                origin for origin in github_targets(body, cfg) if self.allowed(origin)
            )
        )
        if not targets:
            return
        if not delivery:
            delivery = hashlib.sha256(
                json.dumps([kind, body], sort_keys=True).encode()
            ).hexdigest()
        targets = [
            origin
            for origin in targets
            if not self.store.get(f"accepted:github:{delivery}:{origin}")
        ]
        if not targets:
            return
        post = build_post(kind, body)
        link = await self.github_presentation.shorten(post.url)
        image = await self.github_presentation.card(post) if self.send_media else None
        for origin in targets:
            self.enqueue(
                f"github:{delivery}:{origin}",
                origin,
                link if image and link else post.text(link),
                payload={"image": image} if image else None,
            )

    async def github_mq_event(self, value):
        if value.get("type") != "webhook":
            return
        wrapped = value.get("data")
        if not isinstance(wrapped, dict) or not isinstance(
            wrapped.get("headers", {}), dict
        ):
            raise ValueError("Invalid GitHub MQ envelope")
        headers = {
            str(key).lower(): value for key, value in wrapped.get("headers", {}).items()
        }

        def header(name):
            value = headers.get(name, "")
            if isinstance(value, list):
                value = value[0] if value else ""
            if not isinstance(value, str):
                raise ValueError("Invalid GitHub MQ header")
            return value

        body = wrapped.get("body")
        if isinstance(body, str):
            body = json.loads(body)
        await self.github_event(
            header("x-github-event"), body, header("x-github-delivery")
        )

    async def repair_event(self, delivery, body):
        for origin in self.config.get("repair", {}).get("event_sessions", []):
            self.enqueue(f"repair:{delivery}:{origin}", origin, repair_event(body))
        raw_origin = self.config.get("repair", {}).get("raw_session", "")
        if raw_origin:
            self.enqueue(
                f"repair-raw:{delivery}:{raw_origin}",
                raw_origin,
                json.dumps(body, ensure_ascii=False, indent=2),
            )

    def event_key(self, rule):
        key = "mc-events:" + rule["session"]
        if rule.get("events_revision"):
            key += ":" + rule["events_revision"]
        return key

    def disabled_events(self, rule):
        return self.store.get(self.event_key(rule), rule.get("disabled_events", []))

    async def minecraft_event(self, cfg, value):
        text = minecraft_message(value)
        if text is None:
            return
        # Source protocol has no event ID. Do not collapse identical legitimate chats.
        import uuid

        delivery = uuid.uuid4().hex
        kind = value["type"]
        presence_key = None
        if kind in {"player_join", "player_quit"}:
            source = value.get("source") or {}
            identity = [
                cfg.get("address", ""),
                source.get("name", ""),
                source.get("display_name", ""),
                value["data"]["player_name"],
            ]
            presence_key = (
                "mc-presence:"
                + hashlib.sha256(
                    json.dumps(identity, ensure_ascii=False).encode()
                ).hexdigest()
            )
        if kind == "player_quit":
            for origin, token in self.store.get(presence_key, {}).items():
                notice_key = "mc-notice:" + token
                notice = self.store.get(notice_key, {})
                notice["active"] = False
                self.store.set(notice_key, notice)
                self.enqueue(
                    "minecraft-recall:" + token,
                    origin,
                    "撤回入服提示",
                    payload={"minecraft_recall": token},
                )
            self.store.delete(presence_key)
        for rule in cfg.get("groups", []):
            disabled = self.disabled_events(rule)
            if (
                rule.get("enabled", True)
                and rule.get("from_client", True)
                and EVENT_TYPES.get(value["type"]) not in disabled
            ):
                if not self.allowed(rule["session"]):
                    continue
                payload = None
                if kind == "player_join":
                    presence = self.store.get(presence_key, {})
                    old_token = presence.get(rule["session"])
                    if old_token and self.store.get("mc-notice:" + old_token, {}).get(
                        "active"
                    ):
                        continue
                    token = uuid.uuid4().hex
                    presence[rule["session"]] = token
                    self.store.set(presence_key, presence)
                    self.store.set(
                        "mc-notice:" + token, {"active": True, "message_ids": []}
                    )
                    payload = {"minecraft_join": token}
                self.enqueue(
                    f"minecraft:{delivery}:{rule['session']}",
                    rule["session"],
                    text,
                    payload=payload,
                )

    async def observe(
        self, origin, sender, name, text, message_id, observed_at, is_bot=False
    ):
        if not self.allowed(origin) or is_bot:
            return
        self.health.last_inbound = time.time()
        now = time.monotonic()
        self.observed = {key: t for key, t in self.observed.items() if now - t < 300}
        key = (origin, message_id)
        if message_id and key in self.observed:
            return
        if message_id:
            self.observed[key] = now
        summary = self.config.get("summary", {})
        if summary.get("enabled") and origin in summary.get("sessions", []):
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
        if self.config.get("bridge_skip_commands", True) and parse_command(text):
            return
        for client in self.bridges:
            rules = [
                r
                for r in client.config.get("groups", [])
                if r.get("session") == origin
                and r.get("enabled", True)
                and r.get("to_client", True)
            ]
            if not rules:
                continue
            # Mapping must be explicitly supplied if the game bridge expects a numeric group ID.
            rule = rules[0]
            value = packet(
                "group_message",
                {
                    "group_id": rule.get("legacy_group_id") or origin,
                    "group_name": rule.get("name", "QQ群"),
                    "sender_id": sender,
                    "sender_name": name,
                    "message": text,
                },
            )
            try:
                await client.send(value)
            except Exception as exc:
                self.log(f"Game bridge send failed: {type(exc).__name__}")

    async def players(self, origin):
        clients = [
            c
            for c in self.bridges
            if any(
                r.get("session") == origin and r.get("enabled", True)
                for r in c.config.get("groups", [])
            )
        ]
        results = await asyncio.gather(
            *(c.query() for c in clients), return_exceptions=True
        )
        lines = []
        bridge_players = {}
        targets = (
            self.config.get("minecraft_servers")
            if self.config.get("minecraft_enabled")
            else []
        )
        names = {target["name"] for target in targets or []}
        for client, batch in zip(clients, results, strict=True):
            bridge_name = client.config.get("name") or "消息桥"
            if isinstance(batch, Exception):
                lines.append(f"{bridge_name}：消息桥连接不可用。")
                continue
            if not batch:
                lines.append(f"{bridge_name}：查询超时！")
                continue
            for value in batch:
                data = value.get("data", {})
                name = client.config.get("name") or (value.get("source") or {}).get(
                    "display_name", "服务器"
                )
                players = data.get("players")
                if not isinstance(players, list) or not all(
                    isinstance(p, dict) for p in players
                ):
                    lines.append(f"{name}：消息桥返回了无效的玩家列表。")
                    continue
                if name in names:
                    bridge_players.setdefault(name, []).extend(players)
                else:
                    lines.append(player_list(name, players))
        if targets and self.services:
            lines.insert(0, await self.services.minecraft(bridge_players))
        return "\n".join(lines) or None

    async def tickets(self, since=None):
        async def fetch_json(url):
            return json.loads(await self.services.fetch(url, ttl=60))

        return await active_tickets(
            fetch_json,
            self.config.get("tickets_url", "https://api.nbtca.space"),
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
        if origin not in self.config.get("repair", {}).get("reminder_sessions", []):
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
        if image:
            try:
                await reply_card(image)
                return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"Ticket card delivery fallback: {type(exc).__name__}")
        return text

    async def ticket_card(self, title, tickets, now):
        """Return the path of a rendered ticket card, or None when rendering fails."""
        path = self.card_directory / f"tickets-{now:%Y%m%d%H%M%S}-{len(tickets)}.png"
        try:
            urls = list(
                dict.fromkeys(
                    url
                    for t in tickets
                    if (url := (t.get("member") or {}).get("avatar"))
                )
            )
            assets = self.github_presentation.assets
            images = await asyncio.gather(*(assets.avatar(url) for url in urls))
            await asyncio.to_thread(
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

    async def scheduler_loop(self):
        while True:
            await self.tick(datetime.now(TZ))
            await asyncio.sleep(60)

    async def tick(self, now):
        async with self.scheduler_busy:
            jobs = [
                self.calendar_refresh,
                self.calendar_tick,
                self.repair_tick,
                self.summary_tick,
            ]
            if self.news:
                jobs.append(self.news.tick)
            for job in jobs:
                try:
                    await job(now)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log(f"{job.__name__} failed: {failure_kind(exc)}")
            if now.timestamp() - self.last_prune >= 3600:
                retention = max(
                    1, int(self.config.get("summary", {}).get("retention_days", 7))
                )
                self.store.prune((now - timedelta(days=retention)).timestamp())
                self.github_presentation.prune(self.store.card_paths())
                self.last_prune = now.timestamp()

    async def calendar_refresh(self, now):
        if self.config.get("calendar_enabled"):
            await self.services.calendar_data(max_age=CALENDAR_REFRESH)

    async def calendar_tick(self, now):
        rules = self.config.get("calendar_reminders", [])
        if not self.config.get("calendar_enabled") or not rules:
            return
        cal = await self.services.calendar_data()
        events = await asyncio.to_thread(
            lambda: expand_calendar(
                cal,
                now - timedelta(days=1),
                now + timedelta(days=8),
            )
        )
        for key, origin, text, due in calendar_notifications(
            events, rules, now, self.config.get("club", {})
        ):
            self.enqueue(key, origin, text, due)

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
        for origin in targets:
            if tickets:
                self.enqueue(
                    f"repair-day:{now.date()}:{origin}",
                    origin,
                    ticket_digest(f"【维修工单提醒】{title}", tickets, now),
                    payload={"image": image} if image else None,
                )
            self.store.set(f"repair-day:{now.date()}:{origin}", True)

    def _summary_sessions(self):
        cfg = self.config.get("summary", {})
        if cfg.get("enabled") and cfg.get("scheduled"):
            return cfg.get("sessions", [])
        return []

    def _summary_jobs(self, now):
        cfg = self.config.get("summary", {})
        start = now.replace(
            hour=cfg.get("hour", 0),
            minute=cfg.get("minute", 0),
            second=0,
            microsecond=0,
        )
        if start > now:
            start -= timedelta(days=1)
        day = start.date() - timedelta(days=1)
        allowed = set(self.config.get("allowed_sessions", []))
        for origin in self._summary_sessions():
            if origin not in allowed:
                continue
            key = f"summary:{day}:{origin}"
            retry = self.store.get(key + ":retry")
            if retry is None and (now.date(), now.hour) != (start.date(), start.hour):
                continue
            if self.store.get(key + ":done") or self.store.get("accepted:" + key):
                continue
            yield start, day, origin, key, retry

    def summary_failures(self, now):
        """Count unresolved generation failures before the next scheduled run."""
        return sum(retry is not None for *_, retry in self._summary_jobs(now))

    async def summary_tick(self, now):
        cfg = self.config.get("summary", {})
        limit = cfg.get("max_retries", 3)
        for start, day, origin, key, retry in self._summary_jobs(now):
            if retry is not None and (not retry or now.timestamp() < retry):
                continue
            attempt = self.store.get(key + ":attempts", 0) + 1
            if attempt > limit:
                continue
            self.store.set(key + ":attempts", attempt)
            try:
                text = await self.summary.generate(origin, day)
                if text and origin in self._summary_sessions():
                    self.enqueue(key, origin, text)
                self.store.set(key + ":done", True)
                if retry is not None:
                    self.store.delete(key + ":retry")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                deadline = start + timedelta(days=1)
                # Retry once promptly, then spread the budget over the remaining day.
                due = (
                    now
                    if attempt == 1
                    else now + (deadline - now) / (limit - attempt + 1)
                )
                pending = attempt < limit
                self.store.set(key + ":retry", due.timestamp() if pending else 0)
                action = (
                    f"retry at {due:%Y-%m-%d %H:%M}" if pending else "no retries left"
                )
                self.log(
                    f"Summary for {day} failed ({attempt}/{limit}) "
                    f"with {type(exc).__name__}, {action}"
                )

    async def start_http(self):
        cfg = self.config.get("push_api", {})
        if not cfg.get("enabled") and not cfg.get("health_enabled"):
            return
        if cfg.get("enabled") and len(cfg.get("token", "")) < 24:
            raise ValueError("推送接口 token 至少 24 字符")

        async def push(request):
            if not hmac.compare_digest(
                request.headers.get("Authorization", ""), "Bearer " + cfg["token"]
            ):
                raise web.HTTPUnauthorized()
            try:
                data = await request.json()
                key, origin, text = data["id"], data["session"], data["text"]
                if (
                    not all(isinstance(x, str) for x in (key, origin, text))
                    or not 1 <= len(key) <= 128
                ):
                    raise ValueError("Invalid payload")
                if not self.allowed(origin):
                    raise web.HTTPForbidden()
                self.enqueue("push:" + origin + ":" + key, origin, text)
            except (KeyError, ValueError, TypeError):
                raise web.HTTPBadRequest() from None
            return web.json_response({"status": "queued"}, status=202)

        async def github(request):
            secret = cfg.get("github_secret", "")
            if len(secret) < 24:
                raise web.HTTPNotFound()
            raw = await request.read()
            expected = (
                "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            )
            if not hmac.compare_digest(
                expected, request.headers.get("X-Hub-Signature-256", "")
            ):
                raise web.HTTPUnauthorized()
            try:
                await self.github_event(
                    request.headers.get("X-GitHub-Event", ""),
                    json.loads(raw),
                    request.headers.get("X-GitHub-Delivery", ""),
                )
            except (ValueError, KeyError, TypeError):
                raise web.HTTPBadRequest() from None
            return web.json_response({"status": "accepted"}, status=202)

        app = web.Application(client_max_size=1_000_000)
        if cfg.get("enabled"):
            app.router.add_post("/push", push)
            app.router.add_post("/github", github)
        if cfg.get("health_enabled"):
            app.router.add_get("/healthz", self.health.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", int(cfg.get("port", 6186))).start()
