"""Command-token matching, not substring matching or LLM classification."""

import re
import time
from collections import OrderedDict

from .services import WEEK_RANGE

BINDINGS = {
    "绑定": "bind",
    "验证": "verify_binding",
    "解绑": "unbind",
    "我的绑定": "my_binding",
    "查绑定": "lookup_binding",
    "强制解绑": "force_unbind",
}
ALIASES = {
    **BINDINGS,
    "codex": "reset",
    "codexreset": "reset",
    "早报": "news",
    "资讯": "news",
    "事件": "events",
    "events": "events",
    "总结": "summary",
    "summary": "summary",
    "帮助": "help",
    "help": "help",
    "日程": "schedule",
    "schedule": "schedule",
    "最近日程": "next",
    "next": "next",
    "日程详情": "detail",
    "detail": "detail",
    "工单": "tickets",
    "维修": "repair",
    "tickets": "tickets",
    "查询": "mc",
    "mc": "mc",
    "公告": "announce",
    "announce": "announce",
    "状态": "status",
    "status": "status",
    "ai": "ai",
    "问": "ai",
}
SUMMARY_DAYS = {"": 1, "昨天": 1, "今天": 0, "前天": 2}
EVENTS = {
    "加入": "JoinLeft",
    "聊天": "Chat",
    "死亡": "PlayerDeath",
    "进度": "PlayerAchievement",
}
SLASH = re.compile(r"(?:@nbtca-claw\s+)?[/／]")
PATTERN = re.compile(
    rf"^({SLASH.pattern})?({'|'.join(map(re.escape, ALIASES))})(?:\s+|$)"
)


def is_slash_command(text):
    return bool(SLASH.match(text.lstrip()))


def parse_weeks(text):
    """Return the week count, or the reply text for invalid input."""
    if text and not re.fullmatch(r"[+-]?\d+", text):
        return "参数错误"
    try:
        weeks = int(text or "1")
    except ValueError:
        return "参数错误"
    low, high = WEEK_RANGE
    if not low <= weeks <= high:
        return f"超出范围 [{low},{high}] "
    return weeks


def parse_detail(text):
    """Return (index, weeks), or the reply text for invalid input."""
    parts = text.split(maxsplit=1)
    try:
        index = int(parts[0]) if parts and parts[0].isdecimal() else 0
    except ValueError:
        index = 0
    if index < 1:
        return "请提供日程序号，例如：日程详情 2"
    weeks = parse_weeks(parts[1] if len(parts) > 1 else "")
    return weeks if isinstance(weeks, str) else (index, weeks)


def _bare_query(head, argument):
    if head == "日程":
        return isinstance(parse_weeks(argument), int)
    if head == "日程详情":
        return isinstance(parse_detail(argument), tuple)
    if head == "总结":
        return argument in SUMMARY_DAYS
    if head == "事件":
        return not argument or argument in EVENTS
    if head == "资讯":
        return argument in ("", "早报")
    if head in {"工单", "早报"}:
        return argument in ("", "文字")
    return not argument and head in {"最近日程", "帮助", "状态", "查询"}


def parse_command(text):
    """Accept complete Chinese queries and preserve invalid slash arguments for help."""
    text = text.strip()
    match = PATTERN.match(text)
    if not match:
        return None
    slash, head = match.groups()
    argument = text[match.end() :]
    if not slash and not _bare_query(head, argument):
        return None
    return ALIASES[head], argument


def expire(entries, now, window=300):
    """Evict the oldest timestamps only. Writers move refreshed keys to the end."""
    while entries and now - next(iter(entries.values())) >= window:
        entries.popitem(last=False)


class Gate:
    def __init__(self):
        self.busy = set()
        self.last = OrderedDict()
        self.seen = OrderedDict()

    def enter(self, origin, sender, message_id, cooldown, *, busy_key=None):
        """Return True to admit, None for a replay, False if busy, or the cooldown in seconds."""
        now = time.monotonic()
        expire(self.seen, now)
        expire(self.last, now, max(300, cooldown))
        key = (origin, message_id)
        if message_id and key in self.seen:
            return None
        if message_id:
            self.seen[key] = now
        user = (origin, sender)
        waited = now - self.last.get(user, -1e10)
        if waited < cooldown:
            return cooldown - waited
        if busy_key is None:
            busy_key = origin
        if busy_key in self.busy:
            return False
        self.last[user] = now
        self.last.move_to_end(user)
        self.busy.add(busy_key)
        return True

    def leave(self, busy_key):
        self.busy.discard(busy_key)
