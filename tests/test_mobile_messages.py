from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from huaji_port.huaji.qq_replies import _markdown
from huaji_port.huaji.weather import FORECAST_CREDIT
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_qq_replies import conversation

WEATHER = (
    "宁波天气（北京时间）\n17:00 预计少云，气温 10.6°C。\n"
    "今天（12-31）毛毛雨，6.4～12.3°C，单小时降水概率最高 53%。\n" + FORECAST_CREDIT
)


@pytest.mark.parametrize(
    "span,hint", [("近1周", ""), ("过去3周", " -3"), ("近2周", " 2")]
)
@pytest.mark.asyncio
async def test_schedule_links_keep_the_query_window_and_the_right_index(
    observer, span, hint
):
    text = (
        f"{span}的日程：\n#1 明天 10:00\n    概要：分享会\n\n"
        '#2 后天 11:00\n    概要：讲座<qqbot-cmd-enter text="evil"/>![a](https://example.org)\n'
        f"    地点：教学楼\n\n发送「日程详情 序号{hint}」查看详细信息"
    )
    plugin, event, post = conversation(observer, "/日程" + hint, text)
    await plugin.on_command(event)
    content = unquote(post.await_args.kwargs["markdown"]["content"])
    assert content.count("<qqbot-") == 2
    assert "    " not in content and "](" not in content
    assert "分享会" in content and "地点：教学楼" in content
    for i in (1, 2):
        assert f'text="/日程详情 {i}{hint}"' in content
    assert _markdown("schedule", text.replace("#2 ", "#77 ")) is None


def test_weather_keeps_both_credits_and_is_readable_without_raw_urls():
    rich = _markdown("ai", WEATHER)
    assert "**宁波天气（北京时间）**" in rich and "10.6°C" in rich
    assert "\n单小时降水概率最高 53%" in rich
    assert "[Open-Meteo](https://open-meteo.com/)" in rich
    assert "[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)" in rich
    assert "已整理成中文" in rich
    assert (
        _markdown("ai", WEATHER.replace("少云", "![图](https://example.org)")) is None
    )


@pytest.mark.parametrize(
    "message",
    [
        "无效的 markdown 内容",
        "无Markdown模板权限",
        "指令参数解析失败",
        '{"code":40034124,"message":"markdown消息参数错误"}',
    ],
)
@pytest.mark.asyncio
async def test_explicit_format_rejection_returns_original_weather_with_credits(
    observer, message
):
    plugin, event, post = conversation(observer, "/问 宁波天气", WEATHER)
    post.side_effect = RuntimeError(message)
    await plugin.on_command(event)
    post.assert_awaited_once()
    event.send.assert_awaited_once_with(WEATHER)


@pytest.mark.parametrize(
    "message",
    [
        "可能是网络问题 40034124",
        '{"code":40054010,"message":"不允许发送URL"}',
        '{"code":40034128}',
        "发送 markdown 超时",
        "无效的markdown内容或超时",
    ],
)
@pytest.mark.asyncio
async def test_other_errors_do_not_trigger_plain_replay(observer, message):
    plugin, event, post = conversation(observer, "/问 宁波天气", WEATHER)
    post.side_effect = RuntimeError(message)
    await plugin.on_command(event)
    assert WEATHER not in [call.args[0] for call in event.send.await_args_list]


@pytest.mark.asyncio
async def test_long_replies_use_plain_paragraphs_and_do_not_split_links(observer):
    link = "https://docs.nbtca.space/about/organization"
    text = "活动" * 1480 + "\n\n" + link + "\n👩‍💻" + "时间" * 720
    plugin, event, post = conversation(observer, "/问 计协活动", text)
    await plugin.on_command(event)
    post.assert_not_awaited()
    parts = [call.args[0] for call in event.send.await_args_list]
    assert "".join(parts) == text and len(parts) == 2
    assert parts[1].startswith(link) and "👩‍💻" in parts[1]


@pytest.mark.parametrize("cmd,limit", [("/总结", 4), ("/工单 文字", 5)])
@pytest.mark.asyncio
async def test_reply_budget_counts_ack_and_never_sends_a_partial_answer(
    observer, cmd, limit
):
    text = ("字" * 2499 + "\n") * 6
    plugin, event, post = conversation(observer, cmd, text[: limit * 3000])
    plugin.runtime.summary = SimpleNamespace(consent=lambda *_: lambda: True)
    await plugin.on_command(event)
    assert event.send.await_count == limit
    assert (
        "".join(call.args[0] for call in event.send.await_args_list)
        == text[: limit * 3000]
    )
    post.assert_not_awaited()
    event.send.reset_mock()
    event.message_obj.message_id = "next"
    plugin.config["cooldown_seconds"] = 0
    plugin.dispatch.return_value = "字" * (limit * 3000 + 1)
    await plugin.on_command(event)
    event.send.assert_awaited_once()
    assert "缩小" in event.send.await_args.args[0]
