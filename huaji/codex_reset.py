"""Public Codex reset feeds. Only show posts attributed to Tibo."""

import json
import re
from datetime import datetime

import aiohttp

from .services import TZ

AIHOT = "https://aihot.news/api/v1/codex-resets"
CODEX_RESETS = "https://codex-resets.com/api/v1/resets"
URL = re.compile(r"https?://[^\s，。！？）]+", re.IGNORECASE)


def _posts(feed, data):
    if feed == AIHOT:
        for event in data.get("events", []):
            if event.get("type") not in {"direct_reset", "reset_credit"}:
                continue
            for post in event.get("posts") or []:
                if post.get("author") == "thsottiaux":
                    yield (
                        post.get("publishedAt"),
                        post.get("id"),
                        post.get("fullText") or post.get("text"),
                        event,
                    )
    else:
        for post in data.get("data", []):
            if post.get("source", {}).get("author") == "thsottiaux":
                yield post.get("announced_at"), post.get("id"), post.get("text"), {}


def parse_reset(feed, data):
    records = {}
    for timestamp, post_id, body, event in _posts(feed, data):
        if not re.fullmatch(r"[0-9]{18,20}", str(post_id)):
            continue
        if not isinstance(body, str):
            continue
        body = URL.sub("", body).strip()
        if not body:
            continue
        try:
            published = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            continue
        # One post may report progress and announce another reset.
        key = (published.astimezone(TZ), str(post_id))
        lines = records.setdefault(key, [body[:800]])
        if event.get("title"):
            detail = event["title"]
            schedule = (event.get("schedule") or {}).get("label")
            if schedule and event.get("status") == "announced":
                detail += f"（{schedule}）"
            detail = URL.sub("", detail).strip()
            if detail and detail not in lines:
                lines.append(detail)
    if not records:
        return None
    published, post_id = max(records)
    lines = records[published, post_id]
    source = "AIHOT（中文整理）" if feed == AIHOT else "Codex Resets"
    return "\n".join(
        [
            f"【Codex 额度重置】Tibo · {published:%Y-%m-%d %H:%M}（北京时间）",
            *lines[:4],
            f"来源：{source}，收录可能延迟，个人额度以实际显示为准。",
        ]
    )


async def latest_reset(services):
    for feed in (AIHOT, CODEX_RESETS):
        try:
            raw = await services.fetch(feed, ttl=60)
            result = parse_reset(feed, json.loads(raw))
        except (aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError):
            continue
        if result:
            return result
    return "暂时无法获取 Codex 重置公告，请稍后重试。"
