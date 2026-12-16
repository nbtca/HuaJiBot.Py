"""Ports of Calendar filtering, RepairTeam/Saturday and event text formatting."""

import asyncio
import re
from datetime import datetime, timedelta

from .services import bounded_text, local_datetime, notification_allowed

PORTAL_URL = "https://nbtca.space/repair/admin"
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


def member_name(ticket):
    """Return the assignee's alias, falling back to the member id, or ""."""
    member = ticket.get("member") or {}
    return str(member.get("alias") or member.get("memberId") or "").strip()


async def active_tickets(fetch_json, base, since=None, max_pages=200, concurrency=8):
    """Read all active pages and detail records, keeping only tickets created at or
    after since when it is given; failures do not pretend completeness."""
    base = base.rstrip("/")
    limit = asyncio.Semaphore(concurrency)

    async def bounded(url):
        async with limit:
            return await fetch_json(url)

    async def listed(status):
        ids = []
        for page_index in range(max_pages):
            page = await bounded(
                f"{base}/events?status={status}&order=DESC&limit=50&offset={page_index * 50}"
            )
            if not isinstance(page, list):
                raise ValueError("Invalid Saturday list")
            ids += [
                int(item["eventId"])
                for item in page
                if since is None or timestamp(item["gmtCreate"]) >= since
            ]
            if len(page) < 50:
                return ids
        raise ValueError("工单分页超过上限，拒绝返回不完整汇总")

    async def detailed(event_id):
        detail = await bounded(f"{base}/events/{event_id}")
        if detail.get("status") not in STAGES:
            return None  # Ticket may have closed between list and detail requests.
        last = max(
            [timestamp(detail["gmtCreate"])]
            + [timestamp(log["gmtCreate"]) for log in detail.get("logs", [])]
        )
        return {**detail, "last_activity": last}

    lists = await all_or_first_error(listed(status) for status in STAGES)
    ids = dict.fromkeys(i for page in lists for i in page)
    details = await all_or_first_error(detailed(i) for i in ids)
    return list({t["eventId"]: t for t in details if t is not None}.values())


async def all_or_first_error(coroutines):
    """Await all; on failure cancel the rest and raise the first error unwrapped."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(c) for c in coroutines]
    except ExceptionGroup as errors:
        raise errors.exceptions[0] from None
    return [task.result() for task in tasks]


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
    member = data.get("member_alias") or data.get("member_id")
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
    text = "\n".join(
        str(event.get(key, "")) for key in ["SUMMARY", "DESCRIPTION", "LOCATION"]
    )
    hit = any(keyword in text for keyword in rule.get("keywords", []) if keyword)
    mode = rule.get("mode", "all")
    return hit if mode == "whitelist" else not hit if mode == "blacklist" else True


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
    lines = [
        f"📢 社团事务一周预告（{now:%m月%d日}～{now + timedelta(days=7):%m月%d日}）",
        "以下事务将在一周内到期，请相关负责人提前准备：",
        "",
    ]
    for index, event in enumerate(rows, 1):
        number = NUMBERS[index - 1] if index <= len(NUMBERS) else f"{index}."
        start = local_datetime(event.decoded("DTSTART"))
        lines.append(f"{number} [{start:%m月%d日}] {affair(event)}")
    lines += ["", "✅ 请大家合理安排时间，确保事项按时完成。", SIGNATURE]
    return "\n".join(lines)


def daily_digest(tomorrow, rows):
    lines = ["⏰ 临期提醒", f"明天（{tomorrow:%m月%d日}）截止的社团事务：", ""]
    lines += [f"• {affair(event)}" for event in rows]
    lines += ["", "请务必在截止前完成相关工作！", SIGNATURE]
    return "\n".join(lines)


def calendar_notifications(events, rules, now, club):
    """Yield stable per-occurrence keys and scheduled due times, never send directly."""
    for rule in rules:
        origin = rule["session"]
        matched = [
            e for e in events if notification_allowed(e) and calendar_matches(e, rule)
        ]
        for event in matched:
            start = local_datetime(event.decoded("DTSTART"))
            if not isinstance(event.decoded("DTSTART"), datetime):
                continue
            points = [
                ("start", start - timedelta(minutes=60), start_reminder(start, event))
            ]
            if event.get("DTEND"):
                end = local_datetime(event.decoded("DTEND"))
                points.append(
                    ("end", end - timedelta(minutes=5), end_reminder(end, event))
                )
            for kind, due, text in points:
                if now - timedelta(minutes=2) <= due <= now + timedelta(minutes=15):
                    key = f"calendar:{event.get('UID')}:{start.isoformat()}:{kind}:{origin}"
                    yield key, origin, text, due.timestamp()
        tomorrow = now.date() + timedelta(days=1)
        if club.get("daily", False) and now.hour == club.get("daily_hour", 9):
            rows = sorted(
                (
                    e
                    for e in matched
                    if local_datetime(e.decoded("DTSTART")).date() == tomorrow
                ),
                key=lambda e: local_datetime(e.decoded("DTSTART")),
            )
            if rows:
                yield (
                    f"club:daily:{now.date()}:{origin}",
                    origin,
                    daily_digest(tomorrow, rows),
                    now.timestamp(),
                )
        # .NET Sunday=0; Python Monday=0.
        if (
            club.get("weekly", False)
            and (now.weekday() + 1) % 7 == club.get("weekly_day", 1)
            and now.hour == club.get("weekly_hour", 9)
        ):
            rows = sorted(
                (
                    e
                    for e in matched
                    if now
                    <= local_datetime(e.decoded("DTSTART"))
                    < now + timedelta(days=7)
                ),
                key=lambda e: local_datetime(e.decoded("DTSTART")),
            )
            if rows:
                yield (
                    f"club:weekly:{now.date()}:{origin}",
                    origin,
                    weekly_digest(now, rows),
                    now.timestamp(),
                )


def github_message(kind, body):
    from .github_bridge import build_post, should_broadcast

    return build_post(kind, body).text() if should_broadcast(kind, body) else None


def github_targets(body, config):
    repo = body.get("repository", {})
    routes = config.get("routes", {})
    name = repo.get("full_name", "")
    if name not in routes and repo.get("private", False):
        return []
    return config.get("groups", {}).get(routes.get(name, "default"), [])
