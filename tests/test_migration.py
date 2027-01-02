import asyncio
import hashlib
import hmac
import json
import struct
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from aiohttp import web
from huaji_port.huaji.business import (
    active_tickets,
    calendar_notifications,
    github_targets,
    repair_event,
    stalled,
    ticket_digest,
)
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ, expand_calendar
from huaji_port.huaji.state import State
from huaji_port.huaji.summaries import (
    BRIEF,
    MERGE,
    PART,
    PROMPT,
    Summaries,
    SummaryError,
    chunks,
)
from huaji_port.huaji.transports import MQClient, NSQConsumer, read_nsq_frame
from icalendar import Calendar
from PIL import Image

ORIGIN = "test:GroupMessage:group"
NOW = datetime(2026, 11, 5, 12, tzinfo=TZ)


def config(extra=None):
    return normalize(
        {
            "allowed_sessions": [ORIGIN],
            "tickets_enabled": False,
            "extensions_json": json.dumps(extra or {}),
        }
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"summary": {"sessions": ["other:GroupMessage:group"]}},
        {"summary": {"hour": 24}},
        {"summary": {"max_prompt_chars": 128}},
        {"github": {"routes": {"org/repo": "missing"}}},
        {"minecraft_clients": [{"address": "http://invalid", "groups": []}]},
        {"unknown": True},
        {"summary": {"enabled": "yes"}},
        {"summary": {"provider_id": 1}},
    ],
)
def test_config_rejects_unsafe_or_invalid(extra):
    with pytest.raises(ValueError):
        config(extra)


@pytest.mark.asyncio
async def test_tickets_paginate_details_and_stalled():
    calls = []

    async def fetch(url):
        calls.append(url)
        if "status=" in url:
            if "status=open" in url and "offset=0" in url:
                return [
                    {"eventId": i, "gmtCreate": "2026-11-01T00:00:00+08:00"}
                    for i in range(50)
                ]
            return []
        return {
            "eventId": int(url.rsplit("/", 1)[1]),
            "status": "open",
            "gmtCreate": "2026-11-01T00:00:00+08:00",
            "logs": [{"gmtCreate": "2026-11-04T23:00:00+08:00"}],
        }

    tickets = await active_tickets(
        fetch, "https://example.invalid", NOW - timedelta(days=30)
    )
    assert len(tickets) == 50
    assert any("offset=50" in url for url in calls)
    assert stalled(tickets, NOW, {}) == []
    assert len(stalled(tickets, NOW + timedelta(days=2), {})) == 50


@pytest.mark.asyncio
async def test_ticket_detail_failure_is_not_silent_partial():
    async def fetch(url):
        if "status=" in url:
            return [{"eventId": 1, "gmtCreate": NOW.isoformat()}]
        raise ConnectionError()

    with pytest.raises(ConnectionError):
        await active_tickets(fetch, "https://example.invalid", NOW - timedelta(days=1))


def test_private_repo_needs_explicit_route():
    cfg = {"groups": {"default": [ORIGIN]}, "routes": {}}
    body = {"repository": {"full_name": "org/private", "private": True}}
    assert github_targets(body, cfg) == []
    cfg["routes"]["org/private"] = "default"
    assert github_targets(body, cfg) == [ORIGIN]


@pytest.mark.asyncio
async def test_outbox_retry_does_not_block_other_target_and_survives_restart(tmp_path):
    send = AsyncMock(side_effect=ConnectionError())
    runtime = Runtime(config(), None, tmp_path, send, None, lambda _: None)
    runtime.enqueue("one", ORIGIN, "hello")
    runtime.enqueue("two", ORIGIN, "next")
    assert not runtime.enqueue("no", "other", "secret")
    await runtime.delivery_once()
    assert runtime.store.next()[0] == "two:0"
    send.side_effect = None
    send.return_value = True
    await runtime.delivery_once()
    assert runtime.store.counts() == {"pending": 1, "sent": 1}
    await runtime.close()
    runtime = Runtime(config(), None, tmp_path, send, None, lambda _: None)
    assert runtime.enqueue("two", ORIGIN, "changed")
    assert runtime.store.counts() == {"pending": 1, "sent": 1}
    await runtime.close()


def test_calendar_repeat_skip_all_day_and_filters():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:normal
DTSTART:20261105T050000Z
DTEND:20261105T060000Z
SUMMARY:club repair
RRULE:FREQ=DAILY;COUNT=2
END:VEVENT
BEGIN:VEVENT
UID:skip
DTSTART:20261105T050000Z
DESCRIPTION:[SKIP NOTIFICATION]
SUMMARY:club hidden
END:VEVENT
BEGIN:VEVENT
UID:tentative
DTSTART:20261105T050000Z
RRULE:FREQ=DAILY;COUNT=2
SUMMARY:club NWDC （待定）
END:VEVENT
BEGIN:VEVENT
UID:day
DTSTART;VALUE=DATE:20261105
SUMMARY:club all-day
END:VEVENT
END:VCALENDAR"""
    events = expand_calendar(
        Calendar.from_ical(raw), NOW - timedelta(days=1), NOW + timedelta(days=8)
    )
    rules = [{"session": ORIGIN, "mode": "whitelist", "keywords": ["club"]}]
    jobs = list(calendar_notifications(events, rules, NOW, {}))
    assert len(jobs) == 1 and ":normal:" in jobs[0][0] and jobs[0][3] == NOW.timestamp()
    tomorrow_jobs = list(
        calendar_notifications(events, rules, NOW, {"daily": True, "daily_hour": 12})
    )
    assert any("club:daily:" in j[0] and "repair" in j[2] for j in tomorrow_jobs)
    assert all("NWDC" not in j[2] for j in tomorrow_jobs)


AFFAIRS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:report
DTSTART:20261106T020000Z
DTEND:20261106T030000Z
SUMMARY:提交年度报告
LOCATION:活动室
DESCRIPTION:负责人：张三，周五前交
END:VEVENT
BEGIN:VEVENT
UID:poster
DTSTART:20261109T020000Z
SUMMARY:海报定稿
END:VEVENT
END:VCALENDAR"""


def test_reminders_and_club_digests_match_dotnet_text():
    cal = Calendar.from_ical(AFFAIRS)
    events = expand_calendar(cal, NOW - timedelta(days=1), NOW + timedelta(days=8))
    rules = [{"session": ORIGIN, "mode": "all", "keywords": []}]
    start = datetime(2026, 11, 6, 9, tzinfo=TZ)
    jobs = list(calendar_notifications(events, rules, start, {}))
    assert [j[2] for j in jobs] == [
        "日程提醒（11-06 10:00）：\n提交年度报告 活动室\n负责人：张三，周五前交\n"
        "将于 60 分钟后开始"
    ]
    end = datetime(2026, 11, 6, 10, 55, tzinfo=TZ)
    assert [j[2] for j in calendar_notifications(events, rules, end, {})] == [
        "日程提醒（11-06 11:00）：\n提交年度报告 活动室\n预计于 5 分钟后结束"
    ]
    club = {
        "daily": True,
        "weekly": True,
        "daily_hour": 12,
        "weekly_hour": 12,
        "weekly_day": 4,
    }
    texts = {
        j[0].split(":")[1]: j[2]
        for j in calendar_notifications(events, rules, NOW, club)
        if j[0].startswith("club:")
    }
    assert texts["daily"] == (
        "⏰ 临期提醒\n明天（11月06日）截止的社团事务：\n\n"
        "• 提交年度报告（负责人：张三）\n\n"
        "请务必在截止前完成相关工作！\n—— 社团事务提醒机器人 🤖"
    )
    assert texts["weekly"] == (
        "📢 社团事务一周预告（11月05日～11月12日）\n"
        "以下事务将在一周内到期，请相关负责人提前准备：\n\n"
        "1️⃣ [11月06日] 提交年度报告（负责人：张三）\n"
        "2️⃣ [11月09日] 海报定稿\n\n"
        "✅ 请大家合理安排时间，确保事项按时完成。\n—— 社团事务提醒机器人 🤖"
    )


def test_club_digests_default_on_like_dotnet():
    assert config()["club"]["daily"] and config()["club"]["weekly"]


@pytest.mark.asyncio
async def test_history_scope_midnight_summary_and_cleanup(tmp_path):
    store = State(tmp_path / "s.db")
    start = NOW.replace(hour=0)
    store.record(
        ORIGIN, "before", (start - timedelta(seconds=1)).timestamp(), "u", "yesterday"
    )
    store.record(ORIGIN, "today", start.timestamp(), "u", "today")
    store.record("other", "today", start.timestamp(), "u", "private")
    llm = AsyncMock(return_value="summary")
    summary = Summaries(store, {"min_messages": 1, "max_prompt_chars": 512}, llm)
    await summary.generate(ORIGIN, start.date())
    prompt = llm.await_args.args[1]
    assert "today" in prompt and "yesterday" not in prompt and "private" not in prompt
    store.prune(start.timestamp())
    assert len(store.history(ORIGIN, 0, NOW.timestamp())) == 1
    store.close()


def test_summary_chunks_keep_messages_whole_and_mark_continuations():
    at = NOW.replace(hour=9, minute=5).timestamp()
    rows = [(at, "甲", "a" * 100), (at, "乙", "b" * 100), (at, "丙", "c" * 300)]
    parts = chunks(rows, 256, "2026-11-05")
    assert len(parts) == 5
    assert parts[0] == (
        "以下是 2026-11-05 的群聊记录，第 1/5 段，按时间顺序连续切分。\n"
        f"[09:05] 甲: {'a' * 100}\n"
    )
    assert [p.split("\n", 1)[1] for p in parts[1:]] == [
        f"[09:05] 乙: {'b' * 100}\n",
        f"[09:05] 丙: {'c' * 124}\n",
        f"[09:05] 丙: （续）{'c' * 121}\n",
        f"[09:05] 丙: （续）{'c' * 55}\n",
    ]
    assert all(len(p) <= 256 for p in parts)
    assert len(chunks(rows, 20000, "2026-11-05")) == 1
    with pytest.raises(SummaryError):
        chunks([(at, "x" * 200, "text")], 256, "2026-11-05")


@pytest.mark.asyncio
async def test_summary_prompts_and_header_match_dotnet(tmp_path):
    store = State(tmp_path / "s.db")
    start = NOW.replace(hour=0)
    store.record(ORIGIN, "a", start.timestamp(), "甲", "x" * 150)
    store.record(ORIGIN, "b", start.timestamp() + 60, "乙", "y" * 150)
    llm = AsyncMock(side_effect=["part one", "part two", "【今日要点】\n• done\n"])
    summary = Summaries(store, {"min_messages": 1, "max_prompt_chars": 300}, llm)
    result = await summary.generate(ORIGIN, start.date())
    assert result == "📊 每日聊天总结 (2026-11-05)\n【今日要点】\n• done"
    calls = [c.args for c in llm.await_args_list]
    assert [c[2] for c in calls] == [
        PROMPT + "\n" + PART,
        PROMPT + "\n" + PART,
        PROMPT + "\n" + BRIEF,
    ]
    assert calls[0][1].startswith("以下是 2026-11-05 的群聊记录，第 1/2 段")
    assert calls[2][1] == (
        "以下是 2026-11-05 群聊的分段摘要，第 1/1 组。请合并同类项。\n"
        "【分段摘要 1】\npart one\n\n【分段摘要 2】\npart two\n\n"
    )
    llm = AsyncMock(return_value="brief")
    summary = Summaries(store, {"min_messages": 1, "system_prompt": "custom"}, llm)
    await summary.generate(ORIGIN, start.date())
    assert llm.await_args.args[2] == "custom\n" + BRIEF
    assert MERGE not in llm.await_args.args[2]
    store.close()


@pytest.mark.asyncio
async def test_summary_failure_attempts_are_bounded_and_durable(tmp_path):
    cfg = config(
        {
            "summary": {
                "enabled": True,
                "scheduled": True,
                "sessions": [ORIGIN],
                "hour": 12,
                "max_retries": 2,
            }
        }
    )
    runtime = Runtime(cfg, None, tmp_path, None, None, lambda _: None)
    runtime.summary.generate = AsyncMock(side_effect=ConnectionError())
    for _ in range(4):
        await runtime.summary_tick(NOW)
    assert runtime.summary.generate.await_count == 2
    await runtime.close()
    runtime = Runtime(cfg, None, tmp_path, None, None, lambda _: None)
    runtime.summary.generate = AsyncMock()
    await runtime.summary_tick(NOW)
    runtime.summary.generate.assert_not_awaited()
    await runtime.close()


@pytest.mark.asyncio
async def test_mq_wire_query_and_response_correlation():
    received = []

    async def handler(request):
        assert request.headers["Authorization"] == "Bearer test"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            value = json.loads(message.data)
            received.append(value)
            if value["type"] == "get_player_list_request":
                await ws.send_json(
                    {
                        "type": "get_player_list_response",
                        "source": {"display_name": "MC"},
                        "data": {
                            "request_id": value["data"]["request_id"],
                            "players": [{"name": "p", "ping": 10, "world": "world"}],
                        },
                    }
                )
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    async with aiohttp.ClientSession() as http:
        client = MQClient(
            http,
            {"address": f"http://127.0.0.1:{port}/", "token": "test"},
            AsyncMock(),
            lambda _: None,
        )
        task = asyncio.create_task(client.run())
        try:
            for _ in range(100):
                if client.socket:
                    break
                await asyncio.sleep(0.01)
            result = await client.query(0.1)
            assert result[0]["data"]["players"][0]["name"] == "p"
            assert received[0]["source"]["name"] == "HuaJiBot.Py.MessageBridge"
            assert client.pending == {}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()


@pytest.mark.asyncio
async def test_nsq_frame_bounds():
    reader = asyncio.StreamReader()
    reader.feed_data(struct.pack(">I", 3))
    with pytest.raises(ValueError):
        await read_nsq_frame(reader)


@pytest.mark.asyncio
async def test_nsq_fin_after_persist_and_heartbeat():
    done = asyncio.Event()
    commands = []
    receive = AsyncMock()

    async def serve(reader, writer):
        async def frame(kind, payload):
            writer.write(struct.pack(">II", len(payload) + 4, kind) + payload)
            await writer.drain()

        try:
            assert await reader.readexactly(4) == b"  V2"
            assert await reader.readline() == b"IDENTIFY\n"
            n = struct.unpack(">I", await reader.readexactly(4))[0]
            await reader.readexactly(n)
            await frame(0, b'{"auth_required":false}')
            assert await reader.readline() == b"SUB topic channel\n"
            await frame(0, b"OK")
            assert await reader.readline() == b"RDY 1\n"
            await frame(0, b"_heartbeat_")
            commands.append(await reader.readline())
            await frame(
                2,
                struct.pack(">QH", 0, 1) + b"0123456789abcdef" + b'{"action":"create"}',
            )
            commands.append(await reader.readline())
            assert receive.await_count == 1
            assert await reader.readline() == b"RDY 1\n"
            await frame(
                2,
                struct.pack(">QH", 0, 1) + b"fedcba9876543210" + b'{"action":"close"}',
            )
            assert await reader.readline() == b"FIN fedcba9876543210\n"
            assert await reader.readline() == b"RDY 1\n"
            assert receive.await_count == 2
        finally:
            writer.close()
            await writer.wait_closed()
            done.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    consumer = NSQConsumer(
        {"address": f"127.0.0.1:{port}", "topic": "topic", "channel": "channel"},
        receive,
        lambda _: None,
    )
    task = asyncio.create_task(consumer.consume())
    try:
        await asyncio.wait_for(done.wait(), 3)
        assert commands == [b"NOP\n", b"FIN 0123456789abcdef\n"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_http_push_auth_scope_and_github_signature(tmp_path):
    cfg = config(
        {
            "push_api": {
                "enabled": True,
                "port": 0,
                "token": "t" * 24,
                "github_secret": "s" * 24,
            },
            "github": {"enabled": True, "groups": {"default": [ORIGIN]}},
        }
    )
    runtime = Runtime(cfg, None, tmp_path, None, None, lambda _: None)
    await runtime.start_http()
    site = next(iter(runtime.runner.sites))
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession() as client:
        async with client.post(
            base + "/push", json={"id": "1", "session": ORIGIN, "text": "hello"}
        ) as response:
            assert response.status == 401
        headers = {"Authorization": "Bearer " + "t" * 24}
        async with client.post(
            base + "/push",
            headers=headers,
            json={"id": "1", "session": "other", "text": "hello"},
        ) as response:
            assert response.status == 403
        for _ in range(2):
            async with client.post(
                base + "/push",
                headers=headers,
                json={"id": "1", "session": ORIGIN, "text": "hello"},
            ) as response:
                assert response.status == 202
        body = json.dumps(
            {
                "repository": {
                    "full_name": "org/repo",
                    "default_branch": "main",
                    "private": False,
                },
                "sender": {"login": "user", "type": "User"},
                "ref": "refs/heads/main",
                "commits": [
                    {"id": "abcdef123", "message": "Update", "modified": ["src/app.py"]}
                ],
            }
        ).encode()
        sig = "sha256=" + hmac.new(b"s" * 24, body, hashlib.sha256).hexdigest()
        async with client.post(
            base + "/github",
            data=body,
            headers={
                "X-Hub-Signature-256": sig,
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "delivery",
            },
        ) as response:
            assert response.status == 202
        assert runtime.store.counts() == {"pending": 2}
    await runtime.close()


@pytest.mark.asyncio
async def test_game_bindings(tmp_path):
    from huaji.commands import Commands
    from huaji.routing import parse_command

    cfg = config(
        {
            "minecraft_clients": [
                {"address": "wss://example.invalid", "groups": [{"session": ORIGIN}]}
            ],
            "bridge_skip_commands": False,
            "bridge_binding_verify": False,
        }
    )
    cfg["admin_ids"] = ["admin"]
    runtime = Runtime(cfg, None, tmp_path, AsyncMock(), AsyncMock(), lambda _: None)
    commands = Commands(runtime, None)
    client = SimpleNamespace(config=cfg["minecraft_clients"][0], send=AsyncMock())
    runtime.bridges = [client]

    async def send(text, user="u"):
        return await commands.dispatch(*parse_command(text), ORIGIN, user)

    assert "用法" in await send("/绑定 bad name")
    assert "已绑定" in await send("/绑定 Player")
    assert "先 /解绑" in await send("/绑定 Other")
    assert "其他成员" in await send("/绑定 player", "v")
    assert "Player" in await send("/我的绑定")
    assert "Player" in await send("/查绑定 u", "v")
    assert "管理员" in await send("/强制解绑 u", "v")
    assert runtime.store.game_id("other", "u") is None
    await runtime.observe(ORIGIN, "u", "QQ", "/绑定 Player", "1", NOW.timestamp())
    await runtime.observe(ORIGIN, "u", "QQ", "hello", "2", NOW.timestamp())
    client.send.assert_awaited_once()
    data = client.send.await_args.args[0]["data"]
    assert (data["sender_id"], data["sender_name"]) == ("u", "Player")
    cfg["bridge_bindings"] = False
    assert "未启用" in await send("/解绑")
    await runtime.observe(ORIGIN, "u", "QQ", "hello", "3", NOW.timestamp())
    assert client.send.await_args.args[0]["data"]["sender_name"] == "QQ"
    cfg["bridge_bindings"] = True
    assert "已解除" in await send("/强制解绑 u", "admin")
    assert "已绑定" in await send("/绑定 player", "v")
    assert "已解除" in await send("/解绑", "v")
    await runtime.close()


@pytest.mark.asyncio
async def test_bridge_scope_filters_and_observer_do_not_use_llm(tmp_path):
    cfg = config(
        {
            "minecraft_clients": [
                {
                    "address": "wss://example.invalid",
                    "groups": [
                        {"session": ORIGIN, "to_client": True, "from_client": True}
                    ],
                }
            ]
        }
    )
    llm = AsyncMock()
    runtime = Runtime(cfg, None, tmp_path, AsyncMock(), llm, lambda _: None)
    client = SimpleNamespace(config=cfg["minecraft_clients"][0], send=AsyncMock())
    runtime.bridges = [client]
    await runtime.observe(ORIGIN, "u", "User", "hello", "1", NOW.timestamp())
    await runtime.observe(ORIGIN, "u", "User", "hello", "1", NOW.timestamp())
    await runtime.observe("other", "u", "User", "hello", "2", NOW.timestamp())
    await runtime.observe(
        ORIGIN, "b", "Bot", "hello", "3", NOW.timestamp(), is_bot=True
    )
    await runtime.observe(ORIGIN, "u", "User", "日程", "4", NOW.timestamp())
    client.send.assert_awaited_once()
    assert client.send.await_args.args[0]["data"]["sender_id"] == "u"
    llm.assert_not_awaited()
    runtime.store.set("mc-events:" + ORIGIN, ["Chat"])
    await runtime.minecraft_event(
        client.config,
        {"type": "player_chat", "data": {"player_name": "p", "message": "test"}},
    )
    assert runtime.store.counts() == {}
    await runtime.minecraft_event(
        client.config, {"type": "player_join", "data": {"player_name": "p"}}
    )
    assert runtime.store.counts() == {"pending": 1}
    await runtime.close()


def test_queue_multisegment_transaction_rolls_back_on_collision(tmp_path):
    state = State(tmp_path / "q.db")
    state.bind(ORIGIN)
    state.enqueue("batch:1", ORIGIN, "existing")
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        state.enqueue_parts("batch", ORIGIN, "x" * 3000, NOW.timestamp())
    assert state.db.execute("SELECT 1 FROM queue WHERE id='batch:0'").fetchone() is None
    assert state.get("accepted:batch") is None
    state.close()


def test_all_day_until_and_daylight_saving_recurrence():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:all-day
DTSTART;VALUE=DATE:20261101
RRULE:FREQ=DAILY;UNTIL=20261103
SUMMARY:daily
END:VEVENT
BEGIN:VEVENT
UID:dst
DTSTART;TZID=America/New_York:20261031T090000
DTEND;TZID=America/New_York:20261031T100000
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:dst
END:VEVENT
END:VCALENDAR"""
    events = expand_calendar(
        Calendar.from_ical(raw),
        datetime(2026, 10, 30, tzinfo=TZ),
        datetime(2026, 11, 5, tzinfo=TZ),
    )
    assert len([e for e in events if str(e["UID"]) == "all-day"]) == 3
    dst = sorted(e.decoded("DTSTART") for e in events if str(e["UID"]) == "dst")
    assert [t.hour for t in dst] == [21, 22, 22]


@pytest.mark.asyncio
async def test_delivery_loop_drains_backlog_and_wakes_on_enqueue(tmp_path):
    send = AsyncMock(return_value=True)
    runtime = Runtime(config(), None, tmp_path, send, None, lambda _: None)
    runtime.enqueue("one", ORIGIN, "a")
    runtime.enqueue("two", ORIGIN, "b")
    task = asyncio.create_task(runtime.delivery_loop())
    try:
        async with asyncio.timeout(1):
            while send.await_count < 2:
                await asyncio.sleep(0.01)
        runtime.enqueue("three", ORIGIN, "c")
        async with asyncio.timeout(1):
            while send.await_count < 3:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()


@pytest.mark.asyncio
async def test_ticket_requests_overlap_within_bound():
    active = peak = 0

    async def fetch(url):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        if "status=accepted" in url:
            return [
                {"eventId": i, "gmtCreate": "2026-11-01T00:00:00+08:00"}
                for i in range(20)
            ]
        if "status=" in url:
            return []
        return {
            "eventId": int(url.rsplit("/", 1)[1]),
            "status": "accepted",
            "gmtCreate": "2026-11-01T00:00:00+08:00",
        }

    tickets = await active_tickets(
        fetch, "https://example.invalid", NOW - timedelta(days=30), concurrency=4
    )
    assert sorted(t["eventId"] for t in tickets) == list(range(20))
    assert peak == 4


@pytest.mark.asyncio
async def test_fetch_shares_one_download_per_url():
    from huaji_port.huaji.services import Services

    services = Services({})
    calls = []
    active = peak = 0

    async def download(url):
        nonlocal active, peak
        calls.append(url)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return url.encode()

    services.download = download
    results = await asyncio.gather(
        services.fetch("https://a"),
        services.fetch("https://a"),
        services.fetch("https://b"),
    )
    assert results == [b"https://a", b"https://a", b"https://b"]
    assert sorted(calls) == ["https://a", "https://b"]
    assert peak == 2
    assert await services.fetch("https://a") == b"https://a"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_tickets_without_since_include_old_tickets():
    async def fetch(url):
        if "status=accepted" in url and "offset=0" in url:
            return [
                {"eventId": 711, "gmtCreate": "2026-05-15T14:00:10+08:00"},
                {"eventId": 508, "gmtCreate": "2025-06-06T16:25:04+08:00"},
            ]
        if "status=" in url:
            return []
        return {
            "eventId": int(url.rsplit("/", 1)[1]),
            "status": "accepted",
            "gmtCreate": "2025-06-06T16:25:04+08:00",
        }

    everything = await active_tickets(fetch, "https://example.invalid")
    recent = await active_tickets(
        fetch, "https://example.invalid", datetime(2026, 1, 1, tzinfo=TZ)
    )
    assert [t["eventId"] for t in everything] == [711, 508]
    assert [t["eventId"] for t in recent] == [711]


def ticket(event_id, status, model, problem, member, idle):
    return {
        "eventId": event_id,
        "status": status,
        "model": model,
        "problem": problem,
        "assignee": {"alias": member} if member else None,
        "last_activity": NOW - idle,
    }


def test_ticket_digest_matches_dotnet_layout():
    text = ticket_digest(
        "【维修工单提醒】3 张工单卡住了",
        [
            ticket(785, "committed", "小新14", "清灰", None, timedelta(days=3.5)),
            ticket(801, "open", "拯救者", "换硅脂", None, timedelta(days=2.2)),
            ticket(790, "accepted", "天选4", "清灰", "Skillful Li", timedelta(days=5)),
            ticket(9, "open", None, "蓝屏", None, timedelta(hours=3)),
        ],
        NOW,
    )
    assert text == (
        "【维修工单提醒】3 张工单卡住了\n"
        "待接单：\n"
        "  #801 拯救者 · 换硅脂 · 已 2 天\n"
        "  #9 蓝屏 · 不到 1 天\n"
        "已接单未提交：\n"
        "  #790 天选4 · 清灰 · Skillful Li · 已 5 天\n"
        "待审核：\n"
        "  #785 小新14 · 清灰 · 已 3 天\n"
        "去处理：https://nbtca.space/repair/admin"
    )


def test_repair_event_shows_member_time_and_ticket_link():
    body = {
        "event_id": 900001,
        "action": "create",
        "member_id": "",
        "member_alias": "张三",
        "gmt_create": "2026-09-21T03:45:53Z",
        "model": "ThinkPad",
        "problem": "无法开机",
        "description": "进水了",
    }
    assert repair_event(body) == (
        "【维修 #900001】新报修\n"
        "张三 · 09-21 11:45\n"
        "机型：ThinkPad\n"
        "问题：无法开机\n"
        "说明：进水了\n"
        "去处理：https://nbtca.space/repair/admin?eventid=900001"
    )
    assert repair_event({"event_id": 7, "action": "close", "member_id": "m1"}) == (
        "【维修 #7】审核通过，已结单\n"
        "去处理：https://nbtca.space/repair/admin?eventid=7"
    )


def ticket_runtime(tmp_path, fetch, **repair):
    cfg = config({"repair": {"reminder_sessions": [ORIGIN], **repair}})
    cfg["tickets_enabled"] = True
    services = SimpleNamespace(http=None, fetch=AsyncMock(side_effect=fetch))
    return Runtime(cfg, services, tmp_path, AsyncMock(), None, lambda _: None)


async def saturday(url, ttl):
    if "status=open" in url and "offset=0" in url:
        return json.dumps([{"eventId": 3, "gmtCreate": "2020-01-01T00:00:00+08:00"}])
    if "status=" in url:
        return "[]"
    return json.dumps(
        {"eventId": 3, "status": "open", "gmtCreate": "2020-01-01T00:00:00+08:00"}
    )


@pytest.mark.asyncio
async def test_ticket_command_lists_all_tickets_only_in_reminder_sessions(tmp_path):
    runtime = ticket_runtime(tmp_path, saturday)
    reply = await runtime.ticket_reply(ORIGIN)
    calls = runtime.services.fetch.await_args_list
    assert calls[-1].args[0] == "https://api.nbtca.space/v3/events/3"
    assert reply.startswith("【维修工单】进行中 1 张\n待接单：\n  #3 ")
    assert await runtime.ticket_reply("test:GroupMessage:other") == ""
    runtime.store.close()


@pytest.mark.asyncio
async def test_ticket_command_reports_saturday_failure_and_empty(tmp_path):
    async def down(url, ttl):
        raise ConnectionError()

    async def empty(url, ttl):
        return "[]"

    runtime = ticket_runtime(tmp_path, down)
    assert await runtime.ticket_reply(ORIGIN) == "维修系统暂时无法访问"
    runtime.services.fetch.side_effect = empty
    assert await runtime.ticket_reply(ORIGIN) == "没有进行中的工单"
    runtime.store.close()


@pytest.mark.asyncio
async def test_reminder_keeps_since_filter_and_dotnet_title(tmp_path):
    runtime = ticket_runtime(
        tmp_path, saturday, reminder_enabled=True, since="2019-01-01T00:00:00+08:00"
    )
    runtime.enqueue = Mock()
    await runtime.repair_tick(NOW)
    (_, origin, text), kwargs = runtime.enqueue.call_args
    assert origin == ORIGIN and kwargs["payload"] is None
    assert text.startswith("【维修工单提醒】1 张工单卡住了\n待接单：\n  #3 ")
    runtime.services.fetch.reset_mock()
    runtime.config["repair"]["since"] = "2021-01-01T00:00:00+08:00"
    await runtime.repair_tick(NOW + timedelta(days=1))
    assert runtime.enqueue.call_count == 1
    runtime.store.close()


@pytest.mark.asyncio
async def test_ticket_query_needs_no_since_and_reminder_skips_without_it(tmp_path):
    assert normalize({"allowed_sessions": [ORIGIN], "tickets_enabled": True})[
        "tickets_enabled"
    ]
    runtime = ticket_runtime(tmp_path, saturday, reminder_enabled=True)
    await runtime.repair_tick(NOW)
    runtime.services.fetch.assert_not_awaited()
    runtime.store.close()


@pytest.mark.asyncio
async def test_ticket_command_sends_card_and_falls_back_to_text(tmp_path):
    runtime = ticket_runtime(tmp_path, saturday)
    reply_card = AsyncMock()
    assert await runtime.ticket_reply(ORIGIN, reply_card) is None
    (image,) = reply_card.await_args.args
    assert Path(image).parent == runtime.card_directory and Path(image).is_file()
    reply_card.side_effect = ConnectionError()
    assert (await runtime.ticket_reply(ORIGIN, reply_card)).startswith(
        "【维修工单】进行中 1 张"
    )
    assert (await runtime.ticket_reply(ORIGIN)).startswith("【维修工单】")
    assert reply_card.await_count == 2
    runtime.store.close()


@pytest.mark.asyncio
async def test_ticket_card_fetches_each_member_avatar_once(tmp_path):
    runtime = ticket_runtime(tmp_path, saturday)
    url = "https://avatars.githubusercontent.com/u/1?v=4"
    runtime.github_presentation.assets.avatar = AsyncMock(return_value=None)
    member = {"alias": "李", "avatar": url}
    tickets = [
        {"eventId": i, "status": "open", "assignee": member, "last_activity": NOW}
        for i in (1, 2)
    ]
    assert await runtime.ticket_card("2 张进行中", tickets, NOW)
    runtime.github_presentation.assets.avatar.assert_awaited_once_with(url)
    runtime.store.close()


@pytest.mark.asyncio
async def test_reminder_queues_ticket_card_with_text_fallback(tmp_path):
    runtime = ticket_runtime(
        tmp_path, saturday, reminder_enabled=True, since="2019-01-01T00:00:00+08:00"
    )
    runtime.send_media = AsyncMock(return_value=True)
    runtime.enqueue = Mock()
    await runtime.repair_tick(NOW)
    (_, _, text), kwargs = runtime.enqueue.call_args
    assert text.startswith("【维修工单提醒】1 张工单卡住了")
    assert Path(kwargs["payload"]["image"]).parent == runtime.card_directory
    runtime.store.close()


def test_ticket_card_shows_member_avatar_or_initial(tmp_path):
    from io import BytesIO

    from huaji_port.huaji.business import member_name
    from huaji_port.huaji.ticket_card import render_tickets

    assert member_name({"assignee": {"alias": " 李 "}}) == "李"
    assert member_name({"assignee": None}) == ""
    raw = BytesIO()
    Image.new("RGB", (96, 96), "#0000ff").save(raw, format="PNG")
    url = "https://avatars.githubusercontent.com/u/1?v=4"

    def ticket(event_id, member):
        return {
            "eventId": event_id,
            "status": "accepted",
            "model": "acer",
            "problem": "清灰",
            "assignee": member,
            "last_activity": NOW,
        }

    path = tmp_path / "tickets.png"
    render_tickets(
        path,
        "2 张进行中",
        [ticket(1, {"alias": "李", "avatar": url}), ticket(2, None)],
        NOW,
        avatars={url: raw.getvalue()},
    )
    with Image.open(path) as image:
        assert (0, 0, 255) in {c for _, c in image.getcolors(1_000_000)}
    render_tickets(path, "1 张进行中", [ticket(1, {"userId": "42"})], NOW)
    with Image.open(path) as image:
        assert (0x30, 0x36, 0x3D) in {c for _, c in image.getcolors(1_000_000)}


def test_ticket_card_groups_stages_and_marks_stalled_ages_red(tmp_path):
    from huaji_port.huaji.ticket_card import LATE, STAGE_COLORS, render_tickets

    def ticket(event_id, status, days):
        return {
            "eventId": event_id,
            "status": status,
            "model": "acer",
            "problem": "清灰",
            "last_activity": NOW - timedelta(days=days, hours=1),
        }

    tickets = [ticket(1, "open", 0), ticket(2, "accepted", 5)]
    path = tmp_path / "tickets.png"
    render_tickets(path, "2 张进行中", tickets, NOW)
    with Image.open(path) as image:
        colors = {c for _, c in image.getcolors(1_000_000)}
        assert image.width == 1000 and image.mode == "RGB"
    rgb = lambda value: tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))  # noqa: E731
    assert rgb(STAGE_COLORS["open"]) in colors
    assert rgb(STAGE_COLORS["accepted"]) in colors
    assert rgb(STAGE_COLORS["committed"]) not in colors
    assert rgb(LATE) in colors

    tickets = [ticket(i, "open", 0) for i in range(30)] + [ticket(99, "committed", 0)]
    render_tickets(path, "31 张进行中", tickets, NOW)
    with Image.open(path) as image:
        colors = {c for _, c in image.convert("RGB").getcolors(1_000_000)}
        assert image.height < 1300
    assert rgb(STAGE_COLORS["committed"]) in colors


@pytest.mark.parametrize(
    "base",
    [
        "https://api.nbtca.space",
        "https://api.nbtca.space/",
        "https://api.nbtca.space/v2",
        "https://api.nbtca.space/v2/",
    ],
)
def test_saturday_migrates_saved_default_only(base):
    default = "https://api.nbtca.space/v3"
    assert normalize({})["tickets_url"] == default
    assert normalize({"tickets_url": base})["tickets_url"] == default
    custom = "https://example.invalid/v2"
    assert normalize({"tickets_url": custom})["tickets_url"] == custom


@pytest.mark.parametrize("key", ["assignee", "member"])
def test_ticket_fallback_keeps_identifiers_out_of_qq(key):
    from huaji_port.huaji.business import member_name

    item = {
        "eventId": 42,
        "status": "accepted",
        "last_activity": NOW,
        key: {
            "alias": "  ",
            "memberId": "1234567890",
            "userId": "private-id",
            "email": "private@example.invalid",
        },
    }
    assert member_name(item) == "未设置昵称"
    text = ticket_digest("工单", [item], NOW)
    assert "未设置昵称" in text
    assert "1234567890" not in text
    assert "private" not in text
    assert member_name({**item, "assignee": None}) == ""
