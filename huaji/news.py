"""Juya RSS daily editions shared by manual queries and automatic delivery."""

import asyncio
import time
from datetime import date, datetime
from html.parser import HTMLParser
from xml.etree import ElementTree

from .services import TZ

FEED = "https://daily.juya.uk/rss.xml"
CACHE = "juya:rss"


class Overview(HTMLParser):
    """Read only the overview, skipping reference numbers and external links."""

    def __init__(self):
        super().__init__()
        self.active = False
        self.skip = False
        self.parts = []
        self.lines = []
        self.section = ""
        self.count = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3", "li"):
            self.parts = []
        if tag in ("a", "code", "script", "style"):
            self.skip = True

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in ("a", "code", "script", "style"):
            self.skip = False
        if tag not in ("h2", "h3", "li"):
            return
        text = " ".join("".join(self.parts).split())
        if tag == "h2":
            self.active = text == "概览"
        elif self.active and text:
            if tag == "h3":
                self.section = text
            elif tag == "li":
                if self.section:
                    self.lines.append("【" + self.section + "】")
                    self.section = ""
                self.count += 1
                self.lines.append(f"{self.count}. {text}")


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
        body = (
            "\n".join(overview.lines)
            if overview.count
            else (item.findtext("description") or "").strip()
        )
        if not body:
            continue
        if len(body) > 2150:
            body = body[:2150].rsplit("\n", 1)[0] + "\n…更多请见原文"
        editions[day] = (
            f"【橘鸦 AI 早报】{day}\n{body}\n\n来源：橘鸦 Juya（未经独立核实）\n{link}"
        )
    if not editions:
        raise ValueError("No usable Juya editions")
    return {d: editions[d] for d in sorted(editions, reverse=True)[:10]}


class News:
    def __init__(self, runtime, cfg):
        self.r = runtime
        self.store = runtime.store
        self.lock = asyncio.Lock()
        sessions = cfg.get("sessions", [])
        if not isinstance(sessions, list) or not all(
            runtime.allowed(o) for o in sessions
        ):
            raise ValueError("Invalid news.sessions")
        self.sessions = set(sessions)

    def receives(self, origin):
        # Keep existing opt-ins and opt-outs when upgrading from timed broadcasts.
        return bool(self.store.get("juya:at:" + origin, origin in self.sessions))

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
                        issues = await asyncio.to_thread(parse_feed, bytes(data))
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

    async def tick(self, now):
        day = str(now.astimezone(TZ).date())
        targets = []
        for origin in self.r.config.get("allowed_sessions", []):
            key = f"news:juya:{day}:{origin}"
            if self.receives(origin) and not self.store.get("accepted:" + key):
                targets.append((origin, key))
        if targets and (body := (await self.refresh()).get(day)):
            for origin, key in targets:
                self.r.enqueue(key, origin, body)

    async def command(self, arg):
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
        return note + issues[latest]
