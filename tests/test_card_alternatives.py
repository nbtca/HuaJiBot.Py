from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.qq_replies import _markdown
from huaji_port.huaji.routing import parse_command
from huaji_port.huaji.services import TZ
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_commands import GROUP
from test_commands import commands as commands
from test_help_menu import links

pytestmark = pytest.mark.asyncio


async def test_text_choices_work_without_rendering_or_uploading(commands):
    bot = commands.runtime
    send = AsyncMock()
    day = str(datetime.now(TZ).date())
    bot.news.refresh = AsyncMock(return_value={day: "今日早报"})
    bot.news.card = AsyncMock()
    bot.config["tickets_enabled"] = True
    bot.tickets = AsyncMock(
        return_value=[
            {
                "eventId": i,
                "status": "open",
                "problem": "蓝屏",
                "last_activity": datetime.now(TZ),
            }
            for i in range(1, 16)
        ]
    )
    bot.ticket_card = AsyncMock()

    async def run(text):
        return await commands.dispatch(
            *parse_command(text), GROUP, "u", reply_image=send
        )

    assert await run("工单 文字") == ""
    bot.tickets.assert_not_awaited()
    bot.config["repair"]["reminder_sessions"] = [GROUP]
    actions = links(_markdown("help", commands.help_text(GROUP)))
    assert await run(actions["文字早报"]) == "今日早报"
    assert await run("早报 文字") == "今日早报"
    result = await run(actions["文字工单"])
    assert "#15 蓝屏" in result and result.count("蓝屏") == 15
    bot.ticket_card.assert_not_awaited()
    bot.news.card.assert_not_awaited()
    send.assert_not_awaited()

    bot.ticket_card.return_value = "tickets.png"
    send.return_value = False
    assert await run("/工单") == result
    send.assert_awaited_once()


async def test_switching_to_text_is_immediate_but_repeated_requests_are_limited(
    observer,
):
    bot, event, _, plain = observer
    bot.dispatch = AsyncMock(return_value=None)
    for index, text in enumerate(("/早报", "/早报 文字", "/早报 文字", "/早报")):
        e = event([plain(text)], message_id=str(index))
        e.plain_result = lambda s: SimpleNamespace(use_markdown=lambda _: s)
        await bot.on_command(e)
        assert e.send.await_count == int(index >= 2)
    assert [call.args[:2] for call in bot.dispatch.await_args_list] == [
        ("news", ""),
        ("news", "文字"),
    ]
