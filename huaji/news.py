"""Juya RSS daily editions shared by manual queries and automatic delivery."""

import asyncio
import json
import re
import time
from datetime import date, datetime
from html.parser import HTMLParser
from xml.etree import ElementTree

from .news_card import render_news
from .news_selection import PROMPT, Story, candidates, quota, render, reorder
from .services import TZ
from .shared_io import finish_write, read_limited

FEED = "https://daily.juya.uk/rss.xml"
CACHE = "juya:selection:v1"


class Overview(HTMLParser):
    """Match overview items to the source excerpts by their original URLs."""

    def __init__(self):
        super().__init__()
        self.active = False
        self.skip = ""
        self.parts = []
        self.entries = []
        self.details = {}
        self.url = ""
        self.section = ""
        self.detail_url = ""
        self.reference = ""

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3", "li"):
            self.url = ""
            self.reference = ""
        if tag == "a" and (self.active or not self.url):
            self.url = dict(attrs).get("href") or ""
        if tag in ("h2", "h3", "li", "blockquote"):
            self.parts = []
        if tag in ("code", "script", "style"):
            self.skip = tag

    def handle_data(self, data):
        if self.active and self.skip == "code" and re.fullmatch(r"#[0-9]{1,4}", data):
            self.reference = data[1:]
        elif not self.skip and data.strip() != "↗":
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.skip:
            self.skip = ""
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
            self.details[self.detail_url] = text
            self.detail_url = ""
        elif tag == "li" and self.active and text:
            self.entries.append(
                (self.section or "要闻", text, self.url, self.reference)
            )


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
            Story(section, title, url, overview.details.get(url, ""), reference)
            for section, title, url, reference in overview.entries
        ]
        if stories or description:
            editions[day] = (stories, description)
    if not editions:
        raise ValueError("No usable Juya editions")
    return {d: editions[d] for d in sorted(editions, reverse=True)[:10]}


class News:
    def __init__(self, runtime, cfg, llm=None, fallback=None):
        self.llm = llm if cfg.get("llm_rank", True) else None
        self.fallback = fallback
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

    def _subscribers(self):
        allowed = self.r.config.get("allowed_sessions", [])
        if not allowed:
            return
        # Load legacy overrides once, preserving the configured order for ranking.
        overrides = self.store.namespace("juya:at:")
        if not self.sessions and not overrides:
            return
        for origin in allowed:
            if overrides.get(origin, origin in self.sessions):
                yield origin

    async def _rank(self, origin, pool):
        data = json.dumps(
            [
                dict(
                    id=i,
                    title=s.title[:140],
                    section=s.section[:30],
                    detail=s.detail if len(s.detail) <= 120 else s.excerpt(120),
                )
                for i, s in enumerate(pool)
            ],
            ensure_ascii=False,
        )
        async with asyncio.timeout(20):
            try:
                async with asyncio.timeout(10 if self.fallback else None):
                    return reorder(pool, await self.llm(origin, data, PROMPT)), "model"
            except Exception as exc:
                if (
                    not self.fallback
                    or not self.r.allowed(origin)
                    or not self.receives(origin)
                ):
                    raise
                self.r.log("Juya primary ranking failed: " + type(exc).__name__)
                return reorder(
                    pool, await self.fallback(origin, data, PROMPT)
                ), "backup"

    async def compile(self, feeds):
        today = str(datetime.now(TZ).date())
        cached = self.store.get("juya:editions", {})
        coverage = self.store.get("juya:coverage", {})
        history = {
            day: ([Story("", t) for t in re.findall(r"^\d+\. (.+)", body, re.M)], "")
            for day, body in cached.items()
            if day in feeds
        }
        updates = {}
        for day, feed in feeds.items():
            if day > today:
                continue
            stories, _ = feed
            total = len(stories)
            quality = [total, sum(bool(s.detail) for s in stories)]
            if day in cached and day not in coverage:
                previous = re.search(r"今日共 (\d+) 条", cached[day])
                coverage[day] = [int(previous[1]) if previous else 0, -1]
            if day in cached and quality <= coverage[day]:
                continue
            rows = candidates(day, {**history, day: feed})
            status = "rules"
            if (
                day == today
                and total > 15
                and len(rows) > quota(total)
                and self.llm
                and self.store.get("juya:ranked") != day
                and (origin := next(self._subscribers(), None))
            ):
                pool = [s for s in rows if s.score > 10][:30]
                if len(pool) > quota(total):
                    self.store.set("juya:ranked", day)
                    try:
                        ranked, status = await self._rank(origin, pool)
                        rows = ranked + rows[len(pool) :]
                    except Exception as exc:
                        status = "fallback"
                        self.r.log("Juya ranking fallback: " + type(exc).__name__)
            cached[day] = render(day, feed, rows, ranked=status in {"model", "backup"})
            coverage[day] = quality
            if day == today:
                updates["juya:ranking"] = {"day": day, "status": status}
        result = {day: cached[day] for day in sorted(cached, reverse=True)[:10]}
        updates["juya:editions"] = result
        updates["juya:coverage"] = {d: coverage[d] for d in result if d in coverage}
        self.store.set_many(updates)
        return result

    async def refresh(self):
        async with self.lock:
            state = self.store.get(CACHE, {})
            now = time.time()
            if now < state.get("next", 0):
                return state.get("issues", {})
            headers = {}
            # A 304 on the first refresh after an upgrade would preserve title-only cards.
            if self.store.get("juya:coverage"):
                if state.get("etag"):
                    headers["If-None-Match"] = state["etag"]
                if state.get("modified"):
                    headers["If-Modified-Since"] = state["modified"]
            delay = 300
            try:
                async with self.r.services.http.get(
                    FEED, headers=headers, allow_redirects=False, timeout=12
                ) as response:
                    if response.status == 200:
                        data = await read_limited(response, 4_000_000, "Feed too large")
                        feeds = await asyncio.to_thread(parse_feed, data)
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
                return await finish_write(render_news, self.r.card_directory, day, body)
        except Exception as exc:
            self.r.log(f"Juya card fallback: {type(exc).__name__}")
            return None

    async def tick(self, now):
        subscribers = list(self._subscribers())
        if not subscribers:
            return
        day = str(now.astimezone(TZ).date())
        prefix = f"news:juya:{day}:"
        accepted = self.store.namespace("accepted:" + prefix)
        targets = [origin for origin in subscribers if not accepted.get(origin)]
        if targets and (body := (await self.refresh()).get(day)):
            if body.startswith("【橘鸦 AI 早报】") and not re.search(
                r"^1\. ", body, re.M
            ):
                return
            image = await self.card(day, body) if self.r.send_media else None
            payload = (
                {"image": image, "caption": f"https://daily.juya.uk/issues/{day}/"}
                if image
                else None
            )
            for origin in targets:
                self.r.enqueue(prefix + origin, origin, body, payload=payload)

    async def command(self, arg, reply_card=None):
        arg = arg.strip()
        if arg not in ("", "早报", "文字"):
            return "用法：/早报"
        issues = await self.refresh()
        today = str(datetime.now(TZ).date())
        latest = max((d for d in issues if d <= today), default=None)
        if not latest:
            return "暂未获取到橘鸦早报，请稍后再试。"
        failed = self.store.get(CACHE, {}).get("failures")
        if latest != today:
            note = (
                "今天的早报没取到，先看缓存里的最近一期。\n"
                if failed
                else "今天的早报还没取到，先看最近一期。\n"
            )
        else:
            note = "这次没能更新，先看今天的缓存。\n" if failed else ""
        if (
            arg != "文字"
            and reply_card
            and (image := await self.card(latest, issues[latest]))
        ):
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
