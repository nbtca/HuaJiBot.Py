"""Business services independent of AstrBot; all outbound requests are read-only."""

import asyncio
import json
import re
import time
from collections import OrderedDict
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from dateutil.rrule import rrulestr
from icalendar import Calendar
from mcstatus import JavaServer

from .shared_io import SharedTasks, read_limited

TZ = ZoneInfo("Asia/Shanghai")
_MAX_DOWNLOADS = 8
_MAX_JAVA_QUERIES = 4
_CACHE_ENTRIES = 100
_CACHE_BYTES = 16 * 1024 * 1024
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
        finish = local_datetime(event.decoded("DTEND"))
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


def daily_schedule(cal, now, offset):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=offset
    )
    rows = occurrences(cal, start, start + timedelta(days=1))
    if not rows:
        return f"{start:%m-%d} 没有日程。"
    return "\n\n".join(event_block(row, now, True) for row in rows)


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


def _recurrence(rule, seed):
    if not isinstance(seed, datetime):
        seed = datetime.combine(seed, dt_time.min)
    if seed.tzinfo is None:
        seed = seed.replace(tzinfo=TZ)
    # dateutil requires an aware UNTIL for an aware seed. Interpret floating
    # limits in the event's own zone, without modifying the shared calendar.
    if values := rule.get("UNTIL"):
        until = values[0] if isinstance(values, (list, tuple)) else values
        if not isinstance(until, datetime):
            until = datetime.combine(until, dt_time.max)
        if until.tzinfo is None:
            rule = rule.copy()
            rule["UNTIL"] = [until.replace(tzinfo=seed.tzinfo).astimezone(UTC)]
    return rrulestr(rule.to_ical().decode(), dtstart=seed)


def _starts(event, seed, duration, start_window, end_window):
    dates = {local_datetime(seed)}
    if event.get("RECURRENCE-ID"):
        return dates
    if event.get("RRULE"):
        for index, occurrence in enumerate(_recurrence(event["RRULE"], seed)):
            occurrence = local_datetime(occurrence)
            if index >= 20000:
                raise ValueError("重复日程过于密集，无法在限制内展开")
            if occurrence >= end_window:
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
    return dates


def expand_calendar(cal, start_window, end_window):
    """Expand occurrences overlapping [start_window, end_window), including overrides."""
    events = []
    overrides = {}
    for event in cal.walk("VEVENT"):
        if event.get("RECURRENCE-ID"):
            overrides[
                (str(event.get("UID")), local_datetime(event.decoded("RECURRENCE-ID")))
            ] = event
        else:
            events.append(event)
    events.extend(overrides.values())
    result = []
    for event in events:
        if not event.get("DTSTART"):
            continue
        seed = event.decoded("DTSTART")
        all_day = not isinstance(seed, datetime)
        start = local_datetime(seed)
        end = local_datetime(event.decoded("DTEND", seed))
        duration = event.decoded("DURATION", end - start)
        if all_day and not duration:
            duration = timedelta(days=1)
        for occurrence in _starts(event, seed, duration, start_window, end_window):
            if (
                not event.get("RECURRENCE-ID")
                and (str(event.get("UID")), occurrence) in overrides
            ):
                continue
            finish = occurrence + duration
            if occurrence >= end_window or not (
                finish > start_window or finish == occurrence >= start_window
            ):
                continue
            instance = event.copy()
            for field in ("DTSTART", "DTEND", "DURATION"):
                instance.pop(field, None)
            instance.add("DTSTART", occurrence.date() if all_day else occurrence)
            instance.add("DTEND", finish.date() if all_day else finish)
            result.append(instance)
    return result


class Services:
    def __init__(self, config):
        self.config = config
        self.http = None
        self.cache = OrderedDict()
        self._cache_bytes = 0
        self._lifecycle = asyncio.Lock()
        self._downloads = asyncio.Semaphore(_MAX_DOWNLOADS)
        self._java_queries = asyncio.Semaphore(_MAX_JAVA_QUERIES)
        self._closed = False
        self.inflight = SharedTasks()
        self.parsed = None

    async def start(self):
        async with self._lifecycle:
            if self.http is None:
                self.http = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=15)
                )
                self._closed = False

    async def close(self):
        async with self._lifecycle:
            self._closed = True
            http, self.http = self.http, None
            try:
                await self.inflight.cancel_all()
            finally:
                self.cache.clear()
                self._cache_bytes = 0
                self.parsed = None
                if http is not None:
                    await http.close()

    async def download(self, url):
        if not url.startswith(("https://", "http://")):
            raise ValueError("请配置 HTTP(S) 服务地址")
        if self.http is None:
            raise RuntimeError("服务未初始化")
        async with self.http.get(url) as response:
            response.raise_for_status()
            return await read_limited(response, 2_000_000, "服务响应超过 2 MB")

    async def fetch(self, url, ttl=60):
        cached = self.cache.get(url)
        if cached and time.monotonic() - cached[0] < ttl:
            self.cache.move_to_end(url)
            return cached[1]
        return await self.inflight.run(url, self._fetch, url)

    async def _fetch(self, url):
        async with self._downloads:
            raw = await self.download(url)
        if previous := self.cache.pop(url, None):
            self._cache_bytes -= len(previous[1])
        self.cache[url] = (time.monotonic(), raw)
        self._cache_bytes += len(raw)
        while len(self.cache) > _CACHE_ENTRIES or self._cache_bytes > _CACHE_BYTES:
            _, (_, evicted) = self.cache.popitem(last=False)
            self._cache_bytes -= len(evicted)
        return raw

    async def calendar_data(self, max_age=CALENDAR_MAX_AGE):
        """Return the parsed calendar, downloading inline only when none is fresh enough."""
        url = self.config.get("calendar_url", "")
        parsed = self.parsed
        if parsed and parsed[2] == url and time.monotonic() - parsed[0] < max_age:
            return parsed[1]
        return await self.inflight.run(("calendar", url), self._refresh_calendar, url)

    async def _refresh_calendar(self, url):
        raw = await self.fetch(url, ttl=0)
        # The scheduler keys expanded occurrences by identity for one refresh period.
        cal = await asyncio.to_thread(Calendar.from_ical, raw)
        self.parsed = (time.monotonic(), cal, url)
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
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
            return "\n".join(
                f"{target['name']}\n状态查询失败（{type(result).__name__}）"
                if isinstance(result, Exception)
                else result
                for target, result in zip(targets, results, strict=True)
            )
        return await self.minecraft_status({"name": "Minecraft", "address": address})

    async def minecraft_status(self, target, bridge_players=None):
        name = target["name"]
        if bridge_players is not None:
            return player_list(name, bridge_players)
        if path := target.get("player_snapshot"):
            try:
                players = await asyncio.to_thread(snapshot_players, path)
            except (OSError, ValueError):
                pass  # Fall back to the status response and its player sample.
            else:
                return player_list(name, players)
        address = target["address"].strip()
        status = None
        try:
            if self._closed:
                raise RuntimeError("服务未初始化")
            status = await self.inflight.run(
                ("java", address), self._java_status, address
            )
            lines = [f"{name}：{status.players.online} 人在线"]
        except Exception as exc:
            lines = [f"{name}：状态查询失败（{type(exc).__name__}）"]
        if path:
            lines.append("玩家详情暂不可用（快照缺失、过期或无效）")
        if status and (sample := getattr(status.players, "sample", None)):
            lines.append("状态响应中的玩家样本：")
            lines.extend(bounded_text(p.name, 64) for p in sample)
        return "\n".join(lines)

    async def _java_status(self, address):
        async with self._java_queries:
            server = await JavaServer.async_lookup(address, timeout=5)
            return await server.async_status()
