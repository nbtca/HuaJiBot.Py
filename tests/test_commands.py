"""Command and gate contracts without an AstrBot installation."""

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji import REVISION, VERSION, routing, runtime
from huaji_port.huaji.business import PORTAL_URL
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.services import TZ, detail_text, next_text, schedule_text
from huaji_port.huaji.summaries import SummaryError

GROUP = "bot:GroupMessage:test"


@pytest_asyncio.fixture
async def commands(tmp_path):
    config = normalize({"allowed_sessions": [GROUP], "admin_ids": ["admin"]})
    services = SimpleNamespace(
        http=None,
        calendar=AsyncMock(return_value="calendar"),
        minecraft=AsyncMock(return_value="minecraft"),
    )
    generate = AsyncMock(return_value="answer")
    bot = runtime.Runtime(config, services, tmp_path, AsyncMock(), generate, Mock())
    try:
        yield Commands(bot, generate)
    finally:
        await bot.close()


@pytest.mark.parametrize(
    "text, result",
    [
        ("/日程详情 1", ("detail", "1")),
        ("@bot /detail 2 -1", ("detail", "2 -1")),
        ("资讯", ("news", "")),
        ("/早报", ("news", "")),
        ("events 聊天 OFF", ("events", "聊天 OFF")),
    ],
)
def test_command_aliases(text, result):
    assert re.match(routing.PATTERN, text)
    assert routing.parse_command(text) == result


@pytest.mark.asyncio
async def test_commands_respect_scope_and_avoid_model_for_business_queries(commands):
    command = commands.dispatch
    assert "未授权" in await command("ai", "hello", "other", "admin")
    assert "未授权" in await command("schedule", "", "other", "admin")
    assert await command("schedule", "bad", GROUP, "user") == "参数错误"
    assert await command("schedule", "49", GROUP, "user") == "超出范围 [-128,48] "
    assert "请提供日程序号" in await command("detail", "", GROUP, "user")
    assert "请提供日程序号" in await command("detail", "--1", GROUP, "user")
    commands.services.calendar.assert_not_awaited()
    assert await command("schedule", "-2", GROUP, "user") == "calendar"
    commands.services.calendar.assert_awaited_once_with(schedule_text, -2)
    assert await command("next", "", GROUP, "user") == "calendar"
    commands.services.calendar.assert_awaited_with(next_text)
    assert await command("detail", "2 -1", GROUP, "user") == "calendar"
    commands.services.calendar.assert_awaited_with(detail_text, 2, -1)
    assert await command("mc", "", GROUP, "user") == "minecraft"
    assert "未启用" in await command("tickets", "", GROUP, "user")
    assert await command("summary", "", GROUP, "user") is None
    assert "日程详情" in await command("help", "", GROUP, "user")
    assert await command("status", "", GROUP, "user") == (
        f"滑稽插件 v{VERSION} · {REVISION[:10]}\n命令关键词触发；随机回复关闭\n通知队列：{{}}"
    )
    commands.generate.assert_not_awaited()
    commands.config["ai_system_prompt"] = "test prompt"
    assert await command("ai", "question", GROUP, "user") == "answer"
    commands.generate.assert_awaited_once_with(GROUP, "question", "test prompt")
    commands.config["ai_enabled"] = False
    assert "关闭" in await command("ai", "question", GROUP, "user")
    assert commands.generate.await_count == 1


@pytest.mark.asyncio
async def test_card_callbacks_and_text_fallback(commands):
    send = AsyncMock(return_value=True)
    bot = commands.runtime
    command = commands.dispatch
    day = str(datetime.now(TZ).date())
    bot.news.refresh = AsyncMock(return_value={day: "news"})
    bot.news.card = AsyncMock(return_value="news.png")
    assert await command("news", "", GROUP, "user", reply_image=send) is None
    send.assert_awaited_once_with("news.png", f"https://daily.juya.uk/issues/{day}/")
    send.return_value = False
    assert await command("news", "", GROUP, "user", reply_image=send) == "news"
    bot.config["tickets_enabled"] = True
    bot.tickets = AsyncMock(
        return_value=[
            {
                "eventId": 629,
                "status": "open",
                "model": "acer",
                "problem": "清灰",
                "last_activity": datetime.now(TZ),
            }
        ]
    )
    bot.ticket_card = AsyncMock(return_value="tickets.png")
    assert await command("tickets", "", GROUP, "user", reply_image=send) == ""
    bot.tickets.assert_not_awaited()
    bot.config["repair"]["reminder_sessions"] = [GROUP]
    send.return_value = True
    assert await command("tickets", "", GROUP, "user", reply_image=send) is None
    send.assert_awaited_with("tickets.png", f"去处理：{PORTAL_URL}")
    send.side_effect = ConnectionError()
    text = await command("tickets", "", GROUP, "user", reply_image=send)
    assert "#629 acer · 清灰" in text


@pytest.mark.asyncio
async def test_summary_acknowledgement_and_failures(commands):
    commands.config["summary"].update(enabled=True, sessions=[GROUP], timeout_seconds=5)
    ack = AsyncMock()
    day = datetime.now(TZ).date() - timedelta(days=1)
    generate = AsyncMock(side_effect=[TimeoutError(), SummaryError("空总结"), None])
    commands.runtime.summary.generate = generate
    for reply in (
        "总结超时（5s），请稍后再试",
        "总结失败：空总结",
        "该日消息数量不足，未生成总结",
    ):
        assert (
            await commands.dispatch("summary", "", GROUP, "user", reply_text=ack)
            == reply
        )
        ack.assert_awaited_with(f"收到，正在总结 {day} 的聊天记录…")
        generate.assert_awaited_with(GROUP, day)
    assert ack.await_count == 3


@pytest.mark.asyncio
async def test_announcement_and_game_switches_require_admin(commands):
    command = commands.dispatch
    assert "管理员" in await command("announce", "notice", GROUP, "user")
    assert await command("announce", "notice", GROUP, "admin") == "【群公告】\nnotice"
    assert await command("events", "", GROUP, "user") == "未找到群 test 的配置"
    first = {"session": GROUP, "events_revision": "a", "disabled_events": ["JoinLeft"]}
    second = {
        "session": GROUP,
        "events_revision": "b",
        "disabled_events": ["PlayerDeath"],
    }
    commands.config["minecraft_clients"] = [{"groups": [first]}, {"groups": [second]}]
    assert "Minecraft" in await command("help", "", GROUP, "user")
    assert "聊天：开启" in await command("events", "", GROUP, "user")
    assert await command("events", "聊天", GROUP, "user") == (
        "状态 可选：true、false\n当前聊天状态：True"
    )
    assert "管理员" in await command("events", "聊天 关", GROUP, "user")
    assert (
        await command("events", "聊天 OFF", GROUP, "admin")
        == "已 关闭 事件 聊天 的转发"
    )
    assert "聊天：关闭" in await command("events", "", GROUP, "user")
    assert commands.runtime.disabled_events(first) == ["Chat", "JoinLeft"]
    assert commands.runtime.disabled_events(second) == ["Chat", "PlayerDeath"]
    assert (
        await command("events", "聊天 开", GROUP, "admin") == "已 开启 事件 聊天 的转发"
    )
    assert commands.runtime.disabled_events(first) == ["JoinLeft"]
    assert commands.runtime.disabled_events(second) == ["PlayerDeath"]


def test_gate_refresh_order_expiry_and_cooldown(monkeypatch):
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now))
    gate = routing.Gate()
    now = 0
    assert gate.enter(GROUP, "first", "id", 10) is True
    gate.leave(GROUP)
    now = 3
    assert gate.enter(GROUP, "first", "other", 10) == 7
    assert gate.enter(GROUP, "second", "second", 10) is True
    gate.leave(GROUP)
    now = 10
    assert gate.enter(GROUP, "first", "other", 10) is None
    assert gate.enter(GROUP, "first", "refresh", 10) is True
    gate.leave(GROUP)
    now = 299
    assert gate.enter(GROUP, "first", "id", 0) is None
    now = 303
    assert gate.enter(GROUP, "first", "id", 0) is True
    assert (GROUP, "second") not in gate.last
    assert (GROUP, "other") not in gate.seen
    assert (GROUP, "refresh") in gate.seen
    gate.leave(GROUP)
    now = 603
    assert gate.enter(GROUP, "first", "id", 600) == 300


@pytest.mark.asyncio
async def test_observer_deduplicates_across_subscription_changes_and_expires_ids(
    commands, monkeypatch
):
    bot = commands.runtime
    now = 0
    monkeypatch.setattr(
        runtime, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    )
    args = (GROUP, "user", "name", "text", "id", 0)
    await bot.observe(*args)
    bot.config["summary"].update(enabled=True, sessions=[GROUP])
    bridge = SimpleNamespace(config={"groups": [{"session": GROUP}]}, send=AsyncMock())
    bot.bridges = [bridge]
    now = 299
    await bot.observe(*args)
    bridge.send.assert_not_awaited()
    assert bot.store.history(GROUP, 0, 1) == []
    now = 300
    await bot.observe(*args)
    bridge.send.assert_awaited_once()
    assert bot.store.history(GROUP, 0, 1) == [(0, "name", "text")]
    assert bot.health.last_inbound == 300
