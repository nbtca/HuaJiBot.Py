import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest
from huaji_port.huaji.qq_replies import _markdown
from huaji_port.huaji.routing import parse_command
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_commands import GROUP
from test_commands import commands as commands

pytestmark = pytest.mark.asyncio


def links(body):
    assert len(body) <= 3000
    assert "<qqbot-cmd-enter" not in body
    actions = re.findall(
        r'<qqbot-cmd-input text="([^"]+)" show="([^"]+)" reference="false" />', body
    )
    assert len(actions) == body.count("<qqbot-cmd-input") > 0
    for cmd, label in actions:
        assert parse_command(unquote(cmd)) and len(unquote(cmd)) <= 100
    return {unquote(label): unquote(cmd) for cmd, label in actions}


async def test_commands_follow_group_features_and_have_plain_text_fallback(commands):
    settings = commands.config
    settings.update(calendar_enabled=True, tickets_enabled=True)
    settings["summary"].update(enabled=True, sessions=[GROUP])
    settings["repair"]["reminder_sessions"] = [GROUP]
    menu = await commands.dispatch(*parse_command("/帮助"), GROUP, "user")
    body = _markdown("help", menu)
    actions = links(body)
    assert actions["未来一周"] == "/日程"
    assert actions["自由提问"] == "/问 "
    assert actions["昨天总结"] == "/总结 昨天"
    assert actions["查看工单"] == "/工单"
    assert "/维修" not in menu
    assert all(cmd.strip() in menu for cmd in actions.values())
    assert "公告" not in menu and "/schedule" not in menu and "管理员" not in menu
    examples = await commands.dispatch(
        *parse_command(actions["全部用法"]), GROUP, "user"
    )
    assert "/日程 2" in examples and "/公告" in examples and "/工单" in examples
    assert "维修 绑定" not in examples
    assert "日程详情" in _markdown("help", examples)

    settings.update(calendar_enabled=False, ai_enabled=False)
    settings["summary"]["sessions"] = []
    settings["repair"]["reminder_sessions"] = []
    commands.runtime.news = None
    for detail in (False, True):
        menu = commands.help_text(GROUP, full=detail)
        assert not any(
            word in menu for word in ("日程", "总结", "/问", "工单", "早报", "/维修")
        )
    assert links(_markdown("help", commands.help_text(GROUP)))["运行状态"] == "/状态"


async def test_disabled_personal_queries_only_offer_available_alternatives(commands):
    commands.config["tickets_enabled"] = True
    commands.config["repair"]["reminder_sessions"] = [GROUP]
    msg = await commands.dispatch("repair", "", GROUP, "user")
    assert "个人维修查询尚未开启" in msg
    assert links(_markdown("repair", msg)) == {"查看工单": "/工单"}
    assert "/工单" in await commands.dispatch("ai", "帮我查工单 42", GROUP, "user")
    commands.generate.assert_not_awaited()
    commands.config["saturday"].update(client_id="test", origin="https://example.org")
    menu = commands.help_text(GROUP)
    assert links(_markdown("help", menu))["个人查询"] == "/维修"
    assert "/维修 绑定" in commands.help_text(GROUP, full=True)
    commands.config["repair"]["reminder_sessions"] = []
    msg = await commands.dispatch("repair", "", GROUP, "user")
    assert "本群未开启" in msg and "/工单" not in msg


async def test_game_menu_has_game_shortcuts(commands):
    commands.config["minecraft_clients"] = [{"groups": [{"session": GROUP}]}]
    menu = commands.help_text(GROUP)
    actions = links(_markdown("help", menu))
    assert "Minecraft" in menu and actions["在线玩家"] == "/查询"
    assert actions["转发设置"] == "/事件"
    assert "/事件 聊天 关" in commands.help_text(GROUP, full=True)
    assert "提问" not in menu


async def test_help_navigation_preserves_deduplication_and_business_cooldowns(observer):
    bot, event, at, plain = observer
    bot.dispatch = AsyncMock(return_value=None)

    async def run(text, key, mention=False):
        e = event(([at("bot")] if mention else []) + [plain(text)], message_id=key)
        e.plain_result = lambda s: SimpleNamespace(use_markdown=lambda _: s)
        await bot.on_command(e)
        return e

    await run("帮助", "a")
    await run("/帮助 全部", "b", True)
    await run("/帮助 全部", "b", True)
    await run("/日程", "c")
    await run("@nbtca-claw /帮助", "d")
    blocked = await run("/日程", "e")
    assert [call.args[:2] for call in bot.dispatch.await_args_list] == [
        ("help", ""),
        ("help", "全部"),
        ("schedule", ""),
        ("help", ""),
    ]
    blocked.send.assert_awaited_once()
