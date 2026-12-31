"""Read selected Saturday fields over its stateless JSON MCP transport."""

import asyncio
import json
import re
from datetime import datetime
from uuid import uuid4

import aiohttp

from . import VERSION
from .services import TZ
from .shared_io import read_limited

_URL = "https://api.nbtca.space/mcp"
_PROTOCOL = "2026-07-28"
_QUEUE = {"open": "待接", "accepted": "处理中", "committed": "待审核"}
_STATUS = {**_QUEUE, "closed": "已结单", "cancelled": "已取消"}
_LIMIT = 50


class SaturdayError(Exception):
    """Saturday could not provide a verified result."""


class Reauthorize(SaturdayError):
    """Saturday rejected the user's authorization."""


async def _call(http, token, name, arguments):
    if (
        http is None
        or not isinstance(token, str)
        or len(token) > 8192
        or not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token)
        or name not in {"get_profile", "list_events", "get_event"}
    ):
        raise SaturdayError
    request_id = uuid4().hex
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": _PROTOCOL,
        "Mcp-Method": "tools/call",
        "Mcp-Name": name,
    }
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": arguments,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": _PROTOCOL,
                "io.modelcontextprotocol/clientInfo": {
                    "name": "HuaJiBot",
                    "version": VERSION,
                },
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    try:
        async with http.post(
            _URL, json=body, headers=headers, allow_redirects=False, timeout=4
        ) as response:
            if response.status in (401, 403):
                raise Reauthorize
            if response.status != 200 or response.content_type != "application/json":
                raise SaturdayError
            reply = json.loads(await read_limited(response, 512 * 1024))
    except (aiohttp.ClientError, OSError, ValueError, RecursionError):
        raise SaturdayError from None
    if (
        not isinstance(reply, dict)
        or reply.get("jsonrpc") != "2.0"
        or reply.get("id") != request_id
        or "error" in reply
    ):
        raise SaturdayError
    result = reply.get("result")
    if (
        not isinstance(result, dict)
        or result.get("isError", False) is not False
        or not isinstance(result.get("structuredContent"), dict)
    ):
        raise SaturdayError
    return result["structuredContent"]


async def profile_id(http: aiohttp.ClientSession, token: str) -> str:
    """Return only the connected profile ID for the private OAuth callback."""
    account = await _call(http, token, "get_profile", {})
    opaque = account.get("id")
    if not isinstance(opaque, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", opaque):
        raise SaturdayError
    return opaque


def _ticket_number(number):
    if type(number) is not int or not 0 < number < 2**63:
        raise SaturdayError
    return number


async def _ticket(http, token, event_id):
    data = await _call(http, token, "get_event", {"eventId": _ticket_number(event_id)})
    event = data.get("event")
    if not isinstance(event, dict) or _ticket_number(event.get("eventId")) != event_id:
        raise SaturdayError
    status, updated = event.get("status"), event.get("updated")
    if (
        not isinstance(status, str)
        or status not in _STATUS
        or not isinstance(updated, str)
    ):
        raise SaturdayError
    try:
        stamp = datetime.fromisoformat(updated)
        if stamp.tzinfo is None:
            raise SaturdayError
        stamp = stamp.astimezone(TZ)
    except (OverflowError, ValueError):
        raise SaturdayError from None
    return (
        f"{event_id} 号工单{_STATUS[status]}。"
        f"上次更新于 {stamp.month} 月 {stamp.day} 日 {stamp:%H:%M}。"
    )


async def _count(http, token, status, counted):
    numbers = set()
    offset = 0
    for _ in range(20):
        args = {"status": status, "limit": _LIMIT, "offset": offset}
        page = await _call(http, token, "list_events", args)
        events, more = page.get("events"), page.get("hasMore")
        if (
            type(more) is not bool
            or page.get("linkRequired", False) is not False
            or not isinstance(events, list)
            or len(events) > _LIMIT
            or (offset and not events)
        ):
            raise SaturdayError
        previous = len(numbers)
        for event in events:
            if not isinstance(event, dict) or event.get("status") != status:
                raise SaturdayError
            number = _ticket_number(event.get("eventId"))
            if number in counted:
                raise SaturdayError
            numbers.add(number)
        if offset and len(numbers) == previous:
            raise SaturdayError
        cursor = page.get("nextOffset", 0)
        if type(cursor) is not int or cursor != (offset + _LIMIT if more else 0):
            raise SaturdayError
        if not more:
            counted.update(numbers)
            return len(numbers)
        if len(events) != _LIMIT:
            raise SaturdayError
        offset = cursor
    raise SaturdayError


async def query(http: aiohttp.ClientSession, token: str, event_id: int | None) -> str:
    """Return a public status or all three queue counts. Fail on incomplete reads."""
    try:
        async with asyncio.timeout(10):
            if event_id is not None:
                return await _ticket(http, token, event_id)
            counted = set()
            parts = []
            for status, label in _QUEUE.items():
                count = await _count(http, token, status, counted)
                parts.append(f"{count} 单{label}")
            return f"全站还有 {'，'.join(parts)}。查询时间为 {datetime.now(TZ):%H:%M}。"
    except TimeoutError:
        raise SaturdayError from None
