"""Command-token matching, not substring matching or LLM classification."""

import re
import time
from collections import OrderedDict

ALIASES = {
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
# A typed "@name" is plain text, not a mention. Accept it only before a slash command.
TEXT_MENTION = r"@\S+\s+(?=/)"
SLASH = re.compile(r"^(?:@\S+\s+)?[/／]")
PATTERN = (
    r"^(?:"
    + TEXT_MENTION
    + r")?/?(?:"
    + "|".join(map(re.escape, ALIASES))
    + r")(?:\s|$)"
)


def is_slash_command(text):
    return bool(SLASH.match(text.lstrip()))


def parse_command(text):
    text = re.sub("^" + TEXT_MENTION, "", text.strip()).removeprefix("/")
    parts = text.split(maxsplit=1)
    if not parts:
        return None
    head, tail = parts[0], parts[1] if len(parts) > 1 else ""
    command = ALIASES.get(head)
    return (command, tail) if command else None


def expire(entries, now, window=300):
    """Evict the oldest timestamps only. Writers move refreshed keys to the end."""
    while entries and now - next(iter(entries.values())) >= window:
        entries.popitem(last=False)


class Gate:
    def __init__(self):
        self.busy = set()
        self.last = OrderedDict()
        self.seen = OrderedDict()

    def enter(self, origin, sender, message_id, cooldown):
        """Return True to admit, None to drop silently, or the seconds left in cooldown."""
        now = time.monotonic()
        expire(self.seen, now)
        expire(self.last, now, max(300, cooldown))
        key = (origin, message_id)
        if message_id and key in self.seen or origin in self.busy:
            return None
        if message_id:
            self.seen[key] = now
        user = (origin, sender)
        waited = now - self.last.get(user, -1e10)
        if waited < cooldown:
            return cooldown - waited
        self.last[user] = now
        self.last.move_to_end(user)
        self.busy.add(origin)
        return True

    def leave(self, origin):
        self.busy.discard(origin)
