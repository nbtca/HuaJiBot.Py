"""Command and gate contracts without an AstrBot installation."""

import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji import REVISION, VERSION, routing, runtime
from huaji_port.huaji.business import PORTAL_URL
from huaji_port.huaji.commands import HELP, MINECRAFT_HELP, Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.push_rules import PushRulesPanel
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
        ("@nbtca-claw /detail 2 -1", ("detail", "2 -1")),
        ("资讯", ("news", "")),
        ("/早报", ("news", "")),
        ("/events 聊天 OFF", ("events", "聊天 OFF")),
    ],
)
def test_command_aliases(text, result):
    assert re.match(routing.PATTERN, text)
    assert routing.parse_command(text) == result


@pytest.mark.parametrize("alias", routing.ALIASES)
def test_aliases_require_explicit_intent(alias):
    assert routing.parse_command(f"/{alias} text") == (routing.ALIASES[alias], "text")
    assert routing.parse_command(f"{alias} text") is None


@pytest.mark.parametrize(
    "alias", [name for name in routing.ALIASES if name.isascii()] + ["问", "公告"]
)
def test_slash_only_commands_never_trigger_alone(alias):
    assert routing.parse_command(alias) is None
    assert routing.parse_command("/" + alias) == (routing.ALIASES[alias], "")


@pytest.mark.asyncio
async def test_explicit_usage_and_whitespace(commands):
    command = commands.dispatch
    assert "用法" in await command("help", "me", GROUP, "user")
    assert "用法" in await command("status", "update", GROUP, "user")
    assert "用法" in await command("next", "year", GROUP, "user")
    assert "参数错误" in await command("schedule", "1_0", GROUP, "user")
    commands.services.calendar.assert_not_awaited()
    assert await command("detail", "2　-1", GROUP, "user") == "calendar"
    commands.services.calendar.assert_awaited_once_with(detail_text, 2, -1)


@pytest.mark.asyncio
async def test_event_switch_only_writes_active_rules(commands):
    active = {"session": GROUP, "events_revision": "a"}
    disabled = {"session": GROUP, "events_revision": "b", "enabled": False}
    commands.config["minecraft_clients"] = [{"groups": [active, disabled]}]
    result = await commands.dispatch("events", "聊天\t关", GROUP, "admin")
    assert "已 关闭" in result
    assert commands.runtime.disabled_events(active) == ["Chat"]
    assert commands.runtime.disabled_events(disabled) == []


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
        generate.assert_awaited_with(GROUP, day, authorized=ANY)
    assert ack.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["ack", "part", "result", "error", "reopen", "unrelated"]
)
async def test_manual_summary_requires_continuous_consent(commands, stage):
    bot = commands.runtime
    cfg = bot.config["summary"]
    cfg.update(enabled=True, sessions=[GROUP], min_messages=1, max_prompt_chars=256)
    at = (datetime.now(TZ) - timedelta(days=1)).timestamp()
    text = "x" * 300 if stage == "part" else "hello"
    bot.store.record(GROUP, "id", at, "member", text)

    async def acknowledge(_):
        if stage == "ack":
            cfg["sessions"] = []

    class Config(dict):
        def save_config(self):
            pass

    async def model(*_):
        if stage == "part":
            bot.config["allowed_sessions"] = []
        elif stage == "result":
            cfg["enabled"] = False
        elif stage == "error":
            cfg["sessions"] = []
            raise ConnectionError()
        elif stage == "reopen":
            raw = Config(allowed_sessions=[GROUP], admin_ids=["admin"])
            panel = PushRulesPanel(commands, raw)
            for enabled in (False, True):
                snapshot = panel.snapshot()
                snapshot["rules"]["summary"]["enabled"] = enabled
                await panel.save({k: snapshot[k] for k in ("rules", "revision")})
            assert bot.config["summary"]["enabled"]
            assert "_consent_generation" not in json.dumps(raw)
        elif stage == "unrelated":
            bot.config["summary"] = {**cfg, "_consent_generation": {"other": 1}}
        return "report"

    commands.generate.side_effect = model
    result = await commands.dispatch(
        "summary", "", GROUP, "user", reply_text=acknowledge
    )
    if stage == "unrelated":
        assert result.endswith("report")
    else:
        assert result is None
    assert commands.generate.await_count == int(stage != "ack")
    assert GROUP not in bot.summary.busy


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


@pytest.mark.asyncio
async def test_tibo_reset(commands):
    for help_text in (HELP, MINECRAFT_HELP):
        assert "/codex：" in help_text and "/reset" not in help_text
    assert routing.parse_command("/reset") is None
    assert routing.parse_command("/codex") == ("reset", "")
    assert routing.parse_command("/codexreset") == ("reset", "")
    assert routing.parse_command("/resetting") is None
    fetch = commands.services.fetch = AsyncMock()
    dispatch = commands.dispatch
    assert "未授权" in await dispatch("reset", "", "other", "user")
    assert "用法" in await dispatch("reset", "x", GROUP, "user")
    fetch.assert_not_awaited()
    fetch.return_value = b"unavailable"
    assert "暂时无法获取" in await dispatch("reset", "", GROUP, "user")
    fetch.side_effect = TimeoutError
    assert "暂时无法获取" in await dispatch("reset", "", GROUP, "user")
    commands.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_uses_latest_tibo_post_and_groups_events(commands):
    from huaji_port.huaji.codex_reset import AIHOT, CODEX_RESETS

    post = dict(
        author="thsottiaux",
        id="2136595292728484104",
        publishedAt="2026-12-25T22:49:48Z",
        fullText="第二次重置预告 https://x.com/thsottiaux/status/2136595292728484104",
    )
    event = dict(type="direct_reset", posts=[post], title="到账未核实")
    events = [
        dict(
            event,
            posts=[
                dict(
                    post,
                    author="other",
                    publishedAt="2026-12-27T00:00:00Z",
                    fullText="其他",
                )
            ],
        ),
        event,
        dict(
            event,
            title="重置预告",
            status="announced",
            schedule={"label": "北京时间预计 12月27日 08:00 前"},
        ),
        dict(
            event,
            posts=[dict(post, publishedAt="2026-12-24T00:00:00Z", fullText="旧消息")],
        ),
    ]
    fetch = commands.services.fetch = AsyncMock(
        return_value=json.dumps({"events": events})
    )
    result = await commands.dispatch("reset", "", GROUP, "user")
    fetch.assert_awaited_once_with(AIHOT, ttl=60)
    assert "其他" not in result and "旧消息" not in result
    assert result.count("第二次重置预告") == 1
    assert "到账未核实" in result and "12月27日 08:00 前" in result
    assert "2026-12-26 06:49" in result
    assert "https://" not in result and "原帖" not in result

    backup = dict(
        source={"author": post["author"]},
        id=post["id"],
        announced_at=post["publishedAt"],
        text="Reset landed https://t.co/example",
    )
    fetch.side_effect = [TimeoutError(), json.dumps({"data": [backup]})]
    result = await commands.dispatch("reset", "", GROUP, "user")
    fetch.assert_awaited_with(CODEX_RESETS, ttl=60)
    assert "Reset landed" in result and "Codex Resets" in result
    assert "https://" not in result
