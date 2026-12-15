"""Business services independent of AstrBot; all outbound requests are read-only."""

import asyncio
import json
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from dateutil.rrule import rrulestr
from icalendar import Calendar
from mcstatus import JavaServer

TZ = ZoneInfo("Asia/Shanghai")
CALENDAR_REFRESH = 240
# Commands serve a stale calendar this long when refreshes fail, then fetch inline.
CALENDAR_MAX_AGE = 3600


def bounded_text(value, limit=180):
    return str(value or "").replace("\r", " ").replace("\n", " ")[:limit]


def player_line(player):
    ping = player.get("ping")
    latency = f"{ping}ms" if type(ping) is int and ping >= 0 else "未知"
    name = bounded_text(player.get("name"), 64) or "未知玩家"
    world = bounded_text(player.get("world")) or "未知"
    return f"{name} {latency} {world}"


def player_list(name, players):
    if not players:
        return f"{name} 没有玩家在线！"
    return "\n".join([f"{name} 玩家列表：", *(player_line(p) for p in players)])


def snapshot_players(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("snapshot too large")
    report = json.loads(raw)
    if not isinstance(report, dict) or type(report.get("timestamp")) is not int:
        raise ValueError("invalid snapshot")
    if not 0 <= time.time() - report["timestamp"] <= 30:
        raise ValueError("expired snapshot")
    players = report.get("players")
    if not isinstance(players, list) or not all(isinstance(p, dict) for p in players):
        raise ValueError("invalid players")
    return players


def local_datetime(value):
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=TZ) if value.tzinfo is None else value.astimezone(TZ)
        )
    if isinstance(value, date):
        return datetime.combine(value, dt_time.min, TZ)
    raise ValueError("Invalid calendar date")


def notification_allowed(event):
    title = str(event.get("SUMMARY", ""))
    return (
        str(event.get("STATUS", "")).upper() != "CANCELLED"
        and "[skip notification]" not in str(event.get("DESCRIPTION", "")).lower()
        and "（待定）" not in title
        and "(待定)" not in title
    )


WEEKDAYS = "一二三四五六日"
URL = re.compile(r"https?://[^\s<>\"]+")
ANCHOR = re.compile(r'<a href="(.*?)">(.*?)</a>')
WEEK_RANGE = (-128, 48)


def occurrences(cal, start, end):
    """Return (start, end, event) tuples overlapping [start, end), sorted by start."""
    rows = []
    for event in expand_calendar(cal, start, end):
        if not notification_allowed(event):
            continue
        begin = local_datetime(event.decoded("DTSTART"))
        finish = local_datetime(event.decoded("DTEND", event.decoded("DTSTART")))
        if begin < end and (finish > start or finish == begin >= start):
            rows.append((begin, finish, event))
    rows.sort(key=lambda row: row[0])
    return rows


def week_rows(cal, now, weeks):
    start, end = sorted((now, now + timedelta(weeks=weeks)))
    return occurrences(cal, start, end)


def day_label(value, now, with_time=True):
    today = now.date()
    sunday = today - timedelta(days=today.isoweekday() % 7)
    weeks = (value.date() - sunday).days // 7
    weekday = WEEKDAYS[value.weekday()]
    week = {0: f"周{weekday}", 1: f"下周{weekday}", -1: f"上周{weekday}"}.get(weeks, "")
    relative = {0: "今天", 1: "明天", 2: "后天"}.get((value.date() - today).days, "")
    parts = [
        value.strftime("%m-%d" if value.year == now.year else "%Y-%m-%d"),
        relative,
        week,
        value.strftime("%H:%M") if with_time else "全天",
    ]
    return " ".join(part for part in parts if part)


def event_block(row, now, brief=False):
    start, end, event = row
    all_day = not isinstance(event.decoded("DTSTART"), datetime)
    if all_day:
        last = end - timedelta(days=1) if end > start else start
        when = day_label(start, now, False)
        if last.date() != start.date():
            when += " ~ " + day_label(last, now, False)
    elif end.date() != start.date():
        when = f"{day_label(start, now)} ~ {day_label(end, now)}"
    elif end != start:
        when = f"{day_label(start, now)} ~ {end:%H:%M}"
    else:
        when = day_label(start, now)
    indent = "    " if brief else ""
    lines = [when]
    if summary := str(event.get("SUMMARY", "")).strip():
        lines.append(f"{indent}概要：{bounded_text(summary)}")
    if location := str(event.get("LOCATION", "")).strip():
        lines.append(f"{indent}地点：{bounded_text(location)}")
    description = str(event.get("DESCRIPTION", "")).strip()
    if brief:
        if url := URL.search(description):
            lines.append(f"{indent}链接：{url.group()}")
    elif description:
        description = (
            description.replace("\r", "").replace("<br>", "\n").replace("\n\n", "\n")
        )
        description = ANCHOR.sub(
            lambda m: f" {m[1]} " if m[1] == m[2] else f"[链接：{m[2]} ]({m[1]})",
            description,
        )
        lines.append(f"描述：{description}")
    return "\n".join(lines)


def schedule_text(cal, now, weeks=1):
    rows = week_rows(cal, now, weeks)
    span = f"近{weeks}周" if weeks > 0 else f"过去{-weeks}周"
    if not rows:
        return f"{span}没有日程"
    listing = "\n\n".join(
        f"#{index} {event_block(row, now, True)}" for index, row in enumerate(rows, 1)
    )
    hint = "" if weeks == 1 else f" {weeks}"
    return f"{span}的日程：\n{listing}\n\n发送「日程详情 序号{hint}」查看详细信息"


def next_text(cal, now):
    rows = occurrences(cal, now, now + timedelta(days=14))
    return event_block(rows[0], now) if rows else "没有日程"


def detail_text(cal, now, index, weeks=1):
    rows = week_rows(cal, now, weeks)
    if not rows:
        return "没有日程"
    if not 1 <= index <= len(rows):
        return f"序号超出范围 [1,{len(rows)}]"
    return f"#{index} {event_block(rows[index - 1], now)}"


def expand_calendar(cal, start_window, end_window):
    """Expand bounded RFC5545 recurrence, including EXDATE/RDATE and overrides."""
    source = list(cal.walk("VEVENT"))
    overrides = {}
    for event in source:
        if event.get("RECURRENCE-ID"):
            overrides[
                (str(event.get("UID")), local_datetime(event.decoded("RECURRENCE-ID")))
            ] = event
    result = []
    for event in source:
        if event.get("RECURRENCE-ID") or not event.get("DTSTART"):
            continue
        start = local_datetime(event.decoded("DTSTART"))
        end = local_datetime(event.decoded("DTEND", event.decoded("DTSTART")))
        duration = event.decoded("DURATION", end - start)
        if not isinstance(event.decoded("DTSTART"), datetime) and not duration:
            duration = timedelta(days=1)
        dates = {start}
        if event.get("RRULE"):
            seed = event.decoded("DTSTART")
            if isinstance(seed, datetime):
                seed = seed if seed.tzinfo else seed.replace(tzinfo=TZ)
            else:
                seed = datetime.combine(seed, dt_time.min)
            rule = rrulestr(event["RRULE"].to_ical().decode(), dtstart=seed)
            for index, occurrence in enumerate(rule):
                occurrence = local_datetime(occurrence)
                if index >= 20000:
                    raise ValueError("重复日程过于密集，无法在限制内展开")
                if occurrence > end_window:
                    break
                if occurrence + duration >= start_window:
                    dates.add(occurrence)
        for field, remove in (("RDATE", False), ("EXDATE", True)):
            props = event.get(field, [])
            if not isinstance(props, list):
                props = [props]
            for prop in props:
                for item in prop.dts:
                    value = local_datetime(item.dt)
                    if remove:
                        dates.discard(value)
                    else:
                        dates.add(value)
        for occurrence in dates:
            if (str(event.get("UID")), occurrence) in overrides:
                continue
            if occurrence > end_window or occurrence + duration < start_window:
                continue
            instance = event.copy()
            instance.pop("DTSTART", None)
            instance.pop("DTEND", None)
            all_day = not isinstance(event.decoded("DTSTART"), datetime)
            instance.add("DTSTART", occurrence.date() if all_day else occurrence)
            instance.add(
                "DTEND",
                (occurrence + duration).date() if all_day else occurrence + duration,
            )
            result.append(instance)
    for event in overrides.values():
        if (
            event.get("DTSTART")
            and start_window <= local_datetime(event.decoded("DTSTART")) <= end_window
        ):
            result.append(event)
    return result


class Services:
    def __init__(self, config):
        self.config = config
        self.http = None
        self.cache = {}
        self.inflight = {}
        self.parsed = None
        self.calendar_lock = asyncio.Lock()

    async def start(self):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

    async def close(self):
        if self.http:
            await self.http.close()

    async def download(self, url):
        if not url.startswith(("https://", "http://")):
            raise ValueError("请配置 HTTP(S) 服务地址")
        if self.http is None:
            raise RuntimeError("服务未初始化")
        async with self.http.get(url) as response:
            response.raise_for_status()
            content = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                content.extend(chunk)
                if len(content) > 2_000_000:
                    raise ValueError("服务响应超过 2 MB")
        return bytes(content)

    async def fetch(self, url, ttl=60):
        cached = self.cache.get(url)
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        # Concurrent callers for the same URL share one download.
        task = self.inflight.get(url)
        if task is None:
            task = asyncio.ensure_future(self.download(url))
            self.inflight[url] = task
            task.add_done_callback(lambda _: self.inflight.pop(url, None))
        raw = await asyncio.shield(task)
        if len(self.cache) >= 100:
            self.cache.clear()
        self.cache[url] = (time.monotonic(), raw)
        return raw

    async def calendar_data(self, max_age=CALENDAR_MAX_AGE):
        """Return the parsed calendar, downloading inline only when none is fresh enough."""
        parsed = self.parsed
        if parsed and time.monotonic() - parsed[0] < max_age:
            return parsed[1]
        async with self.calendar_lock:
            parsed = self.parsed
            if parsed and time.monotonic() - parsed[0] < max_age:
                return parsed[1]
            raw = await self.download(self.config.get("calendar_url", ""))
            cal = await asyncio.to_thread(Calendar.from_ical, raw)
            self.parsed = (time.monotonic(), cal)
            return cal

    async def calendar(self, render, *args):
        if not self.config.get("calendar_enabled", False):
            return "日程功能未启用。"
        try:
            cal = await self.calendar_data()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return "日历获取失败"
        return await asyncio.to_thread(render, cal, datetime.now(TZ), *args)

    async def minecraft(self, bridge_players=None):
        address = self.config.get("minecraft_address", "").strip()
        targets = self.config.get("minecraft_servers", [])
        if not self.config.get("minecraft_enabled", False) or not (targets or address):
            return "MC 查询未配置。"
        if targets:
            bridge_players = bridge_players or {}
            results = await asyncio.gather(
                *(
                    self.minecraft_status(target, bridge_players.get(target["name"]))
                    for target in targets
                ),
                return_exceptions=True,
            )
            return "\n".join(
                f"{target['name']}\n状态查询失败（{type(result).__name__}）"
                if isinstance(result, Exception)
                else result
                for target, result in zip(targets, results, strict=True)
            )
        return await self.minecraft_status({"name": "Minecraft", "address": address})

    async def minecraft_status(self, target, bridge_players=None):
        address = target["address"].strip()
        name = target["name"]
        if bridge_players is not None:
            return player_list(name, bridge_players)
        status = None
        try:
            server = await JavaServer.async_lookup(address, timeout=5)
            status = await server.async_status()
            lines = [f"{name}：{status.players.online} 人在线"]
        except Exception as exc:
            lines = [f"{name}：状态查询失败（{type(exc).__name__}）"]
        if path := target.get("player_snapshot"):
            try:
                players = await asyncio.to_thread(snapshot_players, path)
            except (OSError, ValueError):
                lines.append("玩家详情暂不可用（快照缺失、过期或无效）")
            else:
                return player_list(name, players)
        if status and (sample := getattr(status.players, "sample", None)):
            lines.append("状态响应中的玩家样本：")
            lines.extend(bounded_text(p.name, 64) for p in sample)
        return "\n".join(lines)
