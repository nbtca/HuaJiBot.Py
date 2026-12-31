from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.services import TZ
from icalendar import Calendar, Event

GROUP = "bot:GroupMessage:authorized"
NOW = datetime(2026, 12, 31, 15, tzinfo=TZ)


@pytest.fixture
def ask():
    calendar = Calendar()
    today = Event()
    today.add("dtstart", NOW.replace(hour=10))
    today.add("summary", "技术分享")
    today.add("location", "西楼 203")
    calendar.add_component(today)
    tomorrow = Event()
    tomorrow.add("dtstart", NOW.date() + timedelta(days=1))
    tomorrow.add("summary", "新年活动")
    calendar.add_component(tomorrow)

    async def read(render, *args):
        return render(calendar, NOW, *args)

    runtime = SimpleNamespace(
        config={"ai_enabled": True},
        allowed=lambda origin: origin == GROUP,
        services=SimpleNamespace(calendar=read),
        ticket_reply=AsyncMock(return_value=""),
        players=AsyncMock(return_value="已连接玩家 2 人"),
    )
    return Commands(runtime, AsyncMock(return_value="模型回答"))


@pytest.mark.asyncio
async def test_date_question_uses_real_day_boundaries_and_location(ask):
    reply = await ask.dispatch(
        "ai", "今天社团有哪些日程？请给出具体的时间和地点。", GROUP, "a"
    )
    assert "技术分享" in reply and "10:00" in reply and "西楼 203" in reply
    assert "新年活动" not in reply
    future = await ask.dispatch("ai", "明天有什么活动？", GROUP, "a")
    assert "新年活动" in future and "技术分享" not in future
    ask.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_answers_never_send_work_orders_or_player_names_to_a_model(ask):
    assert "本群未开启" in await ask.dispatch("ai", "现在有哪些维修工单？", GROUP, "a")
    ask.runtime.ticket_reply.return_value = "工单列表"
    assert await ask.dispatch("ai", "查一下工单", GROUP, "a") == "工单列表"
    assert (
        await ask.dispatch("ai", "MC 服务器现在有谁在线？", GROUP, "a")
        == "已连接玩家 2 人"
    )
    ask.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_requests_cannot_bypass_question_permissions(ask):
    assert "未授权" in await ask.dispatch("ai", "查一下工单", "other", "a")
    ask.config["ai_enabled"] = False
    assert "关闭" in await ask.dispatch("ai", "查一下工单", GROUP, "a")
    ask.runtime.ticket_reply.assert_not_awaited()
    ask.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["帮我写个活动通知", "如何安排日程？"])
async def test_explanations_remain_questions(ask, question):
    assert await ask.dispatch("ai", question, GROUP, "a") == "模型回答"
    ask.runtime.ticket_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["如何设计一个工单系统？", "直角是多少度？"])
async def test_general_questions_get_local_community_guidance(ask, question):
    assert "NBTCA" in await ask.dispatch("ai", question, GROUP, "a")
    ask.runtime.ticket_reply.assert_not_awaited()
    ask.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_weather_lookup_never_falls_back_to_the_model(ask):
    ask.services.fetch = AsyncMock(side_effect=TimeoutError)
    reply = await ask.dispatch("ai", "今天宁波的天气怎么样？", GROUP, "a")
    assert "宁波" in reply and "稍后" in reply
    ask.services.fetch.assert_awaited_once()
    ask.generate.assert_not_awaited()
