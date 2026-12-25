"""Juya RSS daily editions shared by manual queries and automatic delivery."""

import asyncio
import json
import time
from datetime import date, datetime
from html.parser import HTMLParser
from xml.etree import ElementTree

from .news_card import render_news
from .news_selection import PROMPT, Story, candidates, quota, render, reorder
from .services import TZ

FEED = "https://daily.juya.uk/rss.xml"
CACHE = "juya:selection:v1"


class Overview(HTMLParser):
    """Read only the overview, skipping reference numbers and external links."""

    def __init__(self):
        super().__init__()
        self.active = False
        self.skip = False
        self.parts = []
        self.entries = []
        self.details = {}
        self.url = ""
        self.section = ""
        self.detail_url = ""

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3", "li"):
            self.url = ""
        if tag == "a" and (self.active or not self.url):
            self.url = dict(attrs).get("href") or ""
        if tag in ("h2", "h3", "li", "blockquote"):
            self.parts = []
        if tag in ("a", "code", "script", "style"):
            self.skip = True

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in ("a", "code", "script", "style"):
            self.skip = False
        if tag not in ("h2", "h3", "li", "blockquote"):
            return
        text = " ".join("".join(self.parts).split())
        if tag == "h2":
            self.active = text == "概览"
        elif tag == "h3":
            if self.active:
                self.section = text
            else:
                self.detail_url = self.url
        elif tag == "blockquote" and self.detail_url:
            self.details[self.detail_url] = text[:120]
            self.detail_url = ""
        elif tag == "li" and self.active and text:
            self.entries.append((self.section or "要闻", text, self.url))


def parse_feed(data):
    if b"\0" in data or b"<!doctype" in data.lower() or b"<!entity" in data.lower():
        raise ValueError("Unexpected XML declaration")
    editions = {}
    for item in ElementTree.fromstring(data).findall("./channel/item"):
        day = (item.findtext("title") or "").strip()
        try:
            if date.fromisoformat(day).isoformat() != day:
                continue
        except ValueError:
            continue
        link = f"https://daily.juya.uk/issues/{day}/"
        if (item.findtext("link") or "").strip().rstrip("/") != link.rstrip("/"):
            continue
        overview = Overview()
        overview.feed(
            item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
        )
        overview.close()
        description = (item.findtext("description") or "").strip()
        stories = [
            Story(section, title, url, overview.details.get(url, ""))
            for section, title, url in overview.entries
        ]
        if stories or description:
            editions[day] = (stories, description)
    if not editions:
        raise ValueError("No usable Juya editions")
    return {d: editions[d] for d in sorted(editions, reverse=True)[:10]}


class News:
    def __init__(self, runtime, cfg, llm=None):
        self.llm = llm if cfg.get("llm_rank", True) else None
        self.r = runtime
        self.store = runtime.store
        self.lock = asyncio.Lock()
        self.card_lock = asyncio.Lock()
        sessions = cfg.get("sessions", [])
        if not isinstance(sessions, list) or not all(
            runtime.allowed(o) for o in sessions
        ):
            raise ValueError("Invalid news.sessions")
        self.sessions = set(sessions)

    def receives(self, origin):
        # Keep existing opt-ins and opt-outs when upgrading from timed broadcasts.
        return bool(self.store.get("juya:at:" + origin, origin in self.sessions))

    async def compile(self, feeds):
        # Freeze each day's choices across RSS edits, concurrent queries and restarts.
        today = str(datetime.now(TZ).date())
        cached = self.store.get("juya:editions", {})
        result = {}
        for day, feed in feeds.items():
            if day > today:
                continue
            if day in cached:
                result[day] = cached[day]
                continue
            rows = candidates(day, feeds)
            total = len(feed[0])
            origin = next(
                (
                    o
                    for o in self.r.config.get("allowed_sessions", [])
                    if self.receives(o)
                ),
                None,
            )
            if (
                day == today
                and total > 15
                and len(rows) > quota(total)
                and self.llm
                and origin
                and self.store.get("juya:ranked") != day
            ):
                pool = [s for s in rows if s.score > 10][:30]
                if len(pool) > quota(total):
                    self.store.set("juya:ranked", day)
                    data = [
                        dict(
                            id=i,
                            title=s.title[:140],
                            section=s.section[:30],
                            detail=s.detail,
                        )
                        for i, s in enumerate(pool)
                    ]
                    try:
                        async with asyncio.timeout(20):
                            answer = await self.llm(
                                origin, json.dumps(data, ensure_ascii=False), PROMPT
                            )
                        rows = reorder(pool, answer) + rows[len(pool) :]
                    except Exception as exc:
                        self.r.log("Juya ranking fallback: " + type(exc).__name__)
            result[day] = render(day, feed, rows)
        self.store.set("juya:editions", result)
        return result

    async def refresh(self):
        async with self.lock:
            state = self.store.get(CACHE, {})
            now = time.time()
            if now < state.get("next", 0):
                return state.get("issues", {})
            headers = {}
            for key, header in (
                ("etag", "If-None-Match"),
                ("modified", "If-Modified-Since"),
            ):
                if state.get(key):
                    headers[header] = state[key]
            delay = 300
            try:
                async with self.r.services.http.get(
                    FEED, headers=headers, allow_redirects=False, timeout=12
                ) as response:
                    if response.status == 200:
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            data.extend(chunk)
                            if len(data) > 4000000:
                                raise ValueError("Feed too large")
                        feeds = await asyncio.to_thread(parse_feed, bytes(data))
                        issues = await self.compile(feeds)
                        state = dict(
                            issues=issues,
                            etag=response.headers.get("ETag"),
                            modified=response.headers.get("Last-Modified"),
                        )
                    elif response.status != 304 or not state.get("issues"):
                        retry = response.headers.get("Retry-After", "")
                        if retry.isdigit():
                            delay = max(delay, int(retry))
                        raise ValueError(f"HTTP {response.status}")
                state["failures"] = 0
            except Exception as exc:
                state["failures"] = min(5, state.get("failures", 0) + 1)
                delay = max(delay, min(3600, 300 * 2 ** (state["failures"] - 1)))
                self.r.log(f"Juya RSS failed: {type(exc).__name__}")
            state["next"] = now + delay
            self.store.set(CACHE, state)
            return state.get("issues", {})

    async def card(self, day, body):
        try:
            async with self.card_lock:
                return await asyncio.to_thread(
                    render_news, self.r.card_directory, day, body
                )
        except Exception as exc:
            self.r.log(f"Juya card fallback: {type(exc).__name__}")
            return None

    async def tick(self, now):
        day = str(now.astimezone(TZ).date())
        targets = []
        for origin in self.r.config.get("allowed_sessions", []):
            key = f"news:juya:{day}:{origin}"
            if self.receives(origin) and not self.store.get("accepted:" + key):
                targets.append((origin, key))
        if targets and (body := (await self.refresh()).get(day)):
            image = await self.card(day, body) if self.r.send_media else None
            payload = (
                {"image": image, "caption": f"https://daily.juya.uk/issues/{day}/"}
                if image
                else None
            )
            for origin, key in targets:
                self.r.enqueue(key, origin, body, payload=payload)

    async def command(self, arg, reply_card=None):
        if arg.strip() not in ("", "早报"):
            return "用法：/早报"
        issues = await self.refresh()
        today = str(datetime.now(TZ).date())
        latest = max((d for d in issues if d <= today), default=None)
        if not latest:
            return "暂未获取到橘鸦早报，请稍后再试。"
        note = (
            "RSS 暂不可用，以下为缓存。\n"
            if self.store.get(CACHE, {}).get("failures")
            else ""
        )
        if latest != today:
            note += "暂未获取到今日版，以下为最近一期。\n"
        if reply_card and (image := await self.card(latest, issues[latest])):
            try:
                if (
                    await reply_card(
                        image, note + f"https://daily.juya.uk/issues/{latest}/"
                    )
                    is not False
                ):
                    return None
            except Exception as exc:
                self.r.log(f"Juya image delivery fallback: {type(exc).__name__}")
        return note + issues[latest]
