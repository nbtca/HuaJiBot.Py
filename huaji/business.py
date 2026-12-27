"""Ports of Calendar filtering, RepairTeam/Saturday and event text formatting."""

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .services import bounded_text, local_datetime, notification_allowed

PORTAL_URL = "https://nbtca.space/repair/admin"
_TICKET_PAGE_SIZE = 50
STAGES = {"open": "待接单", "accepted": "已接单未提交", "committed": "待审核"}
ACTIONS = {
    "create": "新报修",
    "accept": "已接单",
    "cancel": "报修人已取消",
    "drop": "队员已放弃，重新待接单",
    "commit": "维修完成，待审核",
    "alterCommit": "维修记录已修改，待审核",
    "reject": "审核退回，需重新处理",
    "close": "审核通过，已结单",
    "update": "报修信息已更新",
}


def timestamp(value):
    if not value:
        raise ValueError("Missing service timestamp")
    return local_datetime(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def ticket_url(event_id):
    return f"{PORTAL_URL}?eventid={event_id}"


def ticket_assignee(ticket):
    """Respect a hidden V3 assignee even if a gateway includes legacy data."""
    return ticket.get("assignee", ticket.get("member")) or {}


def member_name(ticket):
    member = ticket_assignee(ticket)
    if not member:
        return ""
    return str(member.get("alias") or "").strip() or "未设置昵称"


def _ticket_id(ticket):
    value = ticket.get("eventId") if isinstance(ticket, dict) else None
    if type(value) is int or (isinstance(value, str) and value.isdecimal()):
        return int(value)
    raise ValueError("Invalid Saturday eventId")


async def active_tickets(fetch_json, base, since=None, max_pages=200, concurrency=8):
    """Read all active pages and detail records, keeping only tickets created at or
    after since when it is given; failures do not pretend completeness."""
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    url = f"{base.rstrip('/')}/events"

    async def listed(status):
        rows = []
        for page_index in range(max_pages):
            page = await fetch_json(
                f"{url}?status={status}&order=DESC&limit={_TICKET_PAGE_SIZE}"
                f"&offset={page_index * _TICKET_PAGE_SIZE}"
            )
            if not isinstance(page, list) or len(page) > _TICKET_PAGE_SIZE:
                raise ValueError("Invalid Saturday list")
            # Even excluded rows can shift the offset of the next page.
            for item in page:
                event_id = _ticket_id(item)
                include = since is None or timestamp(item["gmtCreate"]) >= since
                rows.append((event_id, include))
            if len(page) < _TICKET_PAGE_SIZE:
                return rows
        raise ValueError("工单分页超过上限，拒绝返回不完整汇总")

    async def detailed(event_id):
        detail = await fetch_json(f"{url}/{event_id}")
        if _ticket_id(detail) != event_id:
            raise ValueError("Mismatched Saturday eventId")
        status = detail.get("status")
        if not isinstance(status, str) or not status.strip():
            raise ValueError("Invalid Saturday status")
        if status not in STAGES:
            return None  # Ticket may have closed between list and detail requests.
        last = timestamp(detail["gmtCreate"])
        for log in detail.get("logs", []):
            last = max(last, timestamp(log["gmtCreate"]))
        return {**detail, "last_activity": last}

    lists = await _ticket_map(listed, STAGES, concurrency)
    if any(len(rows) >= _TICKET_PAGE_SIZE for rows in lists):
        # Tickets can move between stages. Require two consecutive matching
        # scans across all stages, allowing one extra scan after a change.
        for _ in range(2):
            previous = lists
            lists = await _ticket_map(listed, STAGES, concurrency)
            if lists == previous:
                break
        else:
            raise ValueError("工单分页持续变动，拒绝返回不完整汇总")
    ids = dict.fromkeys(i for rows in lists for i, include in rows if include)
    details = await _ticket_map(detailed, ids, concurrency)
    return [t for t in details if t is not None]


async def _ticket_map(load, items, concurrency):
    """Bound tasks as well as requests while preserving stage and listing order."""
    pending = enumerate(items)
    results = [None] * len(items)

    async def worker():
        # Each worker takes the next item before yielding to the event loop.
        for index, item in pending:
            results[index] = await load(item)

    await all_or_first_error(worker() for _ in range(min(concurrency, len(items))))
    return results


async def all_or_first_error(coroutines):
    """Await all; on failure cancel the rest and raise the first error unwrapped."""
    tasks = [asyncio.create_task(c) for c in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        # A cancelled request must also stop peers, including blocked page loads.
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def stalled(tickets, now, thresholds):
    return [
        t
        for t in tickets
        if now - t["last_activity"]
        > timedelta(
            days=float(
                thresholds.get(
                    t["status"], {"open": 1, "accepted": 3, "committed": 2}[t["status"]]
                )
            )
        )
    ]


def ticket_digest(title, tickets, now):
    lines = [title]
    for status, label in STAGES.items():
        items = sorted(
            (t for t in tickets if t["status"] == status),
            key=lambda t: t["last_activity"],
        )
        if not items:
            continue
        lines.append(label + "：")
        for t in items:
            member = member_name(t)
            age = max(0, (now - t["last_activity"]).days)
            fields = [
                t.get("model"),
                t.get("problem"),
                member,
                f"已 {age} 天" if age else "不到 1 天",
            ]
            lines.append(
                f"  #{t['eventId']} " + " · ".join(bounded_text(x) for x in fields if x)
            )
    return "\n".join(lines + [f"去处理：{PORTAL_URL}"])


def repair_event(data):
    event_id = data.get("event_id", "?")
    action = data.get("action", "未知动作")
    lines = [f"【维修 #{event_id}】{ACTIONS.get(action, action)}"]
    try:
        when = timestamp(data.get("gmt_create")).strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        when = ""
    member = data.get("member_alias")
    byline = " · ".join(bounded_text(x, 80) for x in (member, when) if x)
    if byline:
        lines.append(byline)
    for label, key in [("机型", "model"), ("问题", "problem"), ("说明", "description")]:
        if data.get(key):
            lines.append(f"{label}：{bounded_text(data[key], 800)}")
    if type(event_id) is int:
        lines.append(f"去处理：{ticket_url(event_id)}")
    return "\n".join(lines)


def calendar_matches(event, rule):
    return _matches_text(_calendar_text(event), rule)


def _matches_text(text, rule):
    mode = rule.get("mode", "all")
    if mode not in ("whitelist", "blacklist"):
        return True
    hit = any(keyword in text for keyword in rule.get("keywords", []) if keyword)
    return hit if mode == "whitelist" else not hit


def _calendar_text(event):
    return "\n".join(
        str(event.get(key, "")) for key in ("SUMMARY", "DESCRIPTION", "LOCATION")
    )


RESPONSIBLE = re.compile(r"(?:负责人|责任人)[：:]\s*([^\n\r）),，]*)", re.IGNORECASE)
NUMBERS = "1️⃣ 2️⃣ 3️⃣ 4️⃣ 5️⃣ 6️⃣ 7️⃣ 8️⃣ 9️⃣ 🔟".split()
SIGNATURE = "—— 社团事务提醒机器人 🤖"


def responsible(event):
    match = RESPONSIBLE.search(str(event.get("DESCRIPTION", "")))
    return match[1].strip()[:20] if match else ""


def affair(event):
    name = str(event.get("SUMMARY", "")) or "未命名事务"
    owner = responsible(event)
    return name + (f"（负责人：{owner}）" if owner else "")


def start_reminder(start, event):
    return "\n".join(
        [
            f"日程提醒（{start:%m-%d %H:%M}）：",
            f"{event.get('SUMMARY', '')} {event.get('LOCATION', '')}",
            str(event.get("DESCRIPTION", "")),
            "将于 60 分钟后开始",
        ]
    )


def end_reminder(end, event):
    return "\n".join(
        [
            f"日程提醒（{end:%m-%d %H:%M}）：",
            f"{event.get('SUMMARY', '')} {event.get('LOCATION', '')}",
            "预计于 5 分钟后结束",
        ]
    )


def weekly_digest(now, rows):
    return _weekly_text(
        now, ((local_datetime(e.decoded("DTSTART")), affair(e)) for e in rows)
    )


def _weekly_text(now, rows):
    lines = [
        f"📢 社团事务一周预告（{now:%m月%d日}～{now + timedelta(days=7):%m月%d日}）",
        "以下事务将在一周内到期，请相关负责人提前准备：",
        "",
    ]
    for index, (start, label) in enumerate(rows, 1):
        number = NUMBERS[index - 1] if index <= len(NUMBERS) else f"{index}."
        lines.append(f"{number} [{start:%m月%d日}] {label}")
    lines += ["", "✅ 请大家合理安排时间，确保事项按时完成。", SIGNATURE]
    return "\n".join(lines)


def daily_digest(tomorrow, rows):
    return _daily_text(tomorrow, map(affair, rows))


def _daily_text(tomorrow, labels):
    lines = ["⏰ 临期提醒", f"明天（{tomorrow:%m月%d日}）截止的社团事务：", ""]
    lines.extend(f"• {label}" for label in labels)
    lines += ["", "请务必在截止前完成相关工作！", SIGNATURE]
    return "\n".join(lines)


@dataclass(slots=True)
class _Reminder:
    text: str
    start: datetime
    daily: bool
    weekly: bool
    label: str
    alerts: list[tuple[str, str, float]]


def _calendar_candidates(events, now, club, filtered):
    """Decode the window and render due reminders once across all subscriptions."""
    earliest, latest = now - timedelta(minutes=2), now + timedelta(minutes=15)
    tomorrow = now.date() + timedelta(days=1)
    week_end = now + timedelta(days=7)
    daily = club.get("daily", False) and now.hour == club.get("daily_hour", 9)
    # .NET Sunday=0; Python Monday=0.
    weekly = (
        club.get("weekly", False)
        and (now.weekday() + 1) % 7 == club.get("weekly_day", 1)
        and now.hour == club.get("weekly_hour", 9)
    )
    for event in events:
        if not notification_allowed(event):
            continue
        value = event.decoded("DTSTART")
        start = local_datetime(value)
        for_day = daily and start.date() == tomorrow
        for_week = weekly and now <= start < week_end
        alerts = []
        if isinstance(value, datetime):
            due = start - timedelta(minutes=60)
            if earliest <= due <= latest:
                key = f"calendar:{event.get('UID')}:{start.isoformat()}:start"
                alerts.append((key, start_reminder(start, event), due.timestamp()))
            if event.get("DTEND"):
                end = local_datetime(event.decoded("DTEND"))
                due = end - timedelta(minutes=5)
                if earliest <= due <= latest:
                    key = f"calendar:{event.get('UID')}:{start.isoformat()}:end"
                    alerts.append((key, end_reminder(end, event), due.timestamp()))
        if alerts or for_day or for_week:
            text = _calendar_text(event) if filtered else ""
            label = affair(event) if for_day or for_week else ""
            yield _Reminder(text, start, for_day, for_week, label, alerts)


def calendar_notifications(events, rules, now, club):
    """Yield stable per-occurrence keys and scheduled due times, never send directly."""
    rules = tuple(rules)
    if not rules:
        return
    filtered = any(rule.get("mode") in ("whitelist", "blacklist") for rule in rules)
    candidates = list(_calendar_candidates(events, now, club, filtered))
    if not candidates:
        return
    tomorrow = now.date() + timedelta(days=1)
    for rule in rules:
        origin = rule["session"]
        rows = []
        for item in candidates:
            if not _matches_text(item.text, rule):
                continue
            for key, text, due in item.alerts:
                yield f"{key}:{origin}", origin, text, due
            if item.daily or item.weekly:
                rows.append(item)
        if not rows:
            continue
        # Alerts follow the source order. Both digests use stable start-time order.
        rows.sort(key=lambda item: item.start)
        daily = [item.label for item in rows if item.daily]
        if daily:
            yield (
                f"club:daily:{now.date()}:{origin}",
                origin,
                _daily_text(tomorrow, daily),
                now.timestamp(),
            )
        weekly = [(item.start, item.label) for item in rows if item.weekly]
        if weekly:
            yield (
                f"club:weekly:{now.date()}:{origin}",
                origin,
                _weekly_text(now, weekly),
                now.timestamp(),
            )


def github_message(kind, body):
    from .github_bridge import build_post, should_broadcast

    return build_post(kind, body).text() if should_broadcast(kind, body) else None


def github_targets(body, config):
    repo = body.get("repository")
    if not isinstance(repo, dict) or not isinstance(repo.get("full_name"), str):
        return []
    routes = config.get("routes", {})
    name = repo["full_name"]
    group = routes.get(name)
    if group is None:
        # Keep the spelling shown in the panel, matching GitHub case-insensitively.
        folded = name.casefold()
        group = next((v for k, v in routes.items() if k.casefold() == folded), None)
    if group is None:
        # Require at least one public signal and agreement from every supplied field.
        if "private" not in repo and "visibility" not in repo:
            return []
        if "private" in repo and repo["private"] is not False:
            return []
        if "visibility" in repo and repo["visibility"] != "public":
            return []
        group = "default"
    return config.get("groups", {}).get(group, [])
