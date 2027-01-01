from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest
from huaji_port.huaji.qq_replies import _markdown, quote_body
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_documents import GROUP
from test_documents import bot as bot
from test_help_menu import links
from test_public_roles import ORGANIZATION
from test_qq_replies import conversation


@pytest.mark.asyncio
async def test_sources_are_separate_from_each_other_and_the_followup(observer):
    bot, event, post = conversation(
        observer,
        "/问 学分怎么申请？",
        "向组织部提交名单。\n参考资料\nhttps://docs.nbtca.space/process/credits\nhttps://docs.nbtca.space/concepts/credits",
    )
    bot.runtime.documents = SimpleNamespace(
        title_for=lambda url: "申请第二课堂学分" if "process" in url else "第二课堂"
    )
    await bot.on_command(event)
    body = unquote(post.await_args.kwargs["markdown"]["content"])
    assert (
        "[申请第二课堂学分](https://docs.nbtca.space/process/credits)\n[第二课堂]"
        in body
    )
    assert ')\n\n<qqbot-cmd-input text="/问 " show="追问" reference="true"' in body
    assert body.startswith("向组织部提交名单。")
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_office_answer_has_a_complete_question_if_quotes_are_unavailable(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [ORGANIZATION]
    text = await bot.dispatch("ai", "第16届会长是谁", GROUP, "u")
    body = unquote(_markdown("ai", text, docs))
    assert 'text="/问 甲乙丙做过什么" show="做过什么" reference="false"' in body
    assert 'show="追问" reference="true"' in body
    assert "/问" not in quote_body(body)


@pytest.mark.asyncio
async def test_help_offers_only_enabled_guides_in_short_rows(bot):
    menu = bot.help_text(GROUP)
    body = _markdown("help", menu)
    actions = links(body)
    assert actions["预约维修"] == "/问 怎么预约维修？"
    assert actions["借教室"] == "/问 办讲座怎么借教室？"
    assert actions["活动报销"] == "/问 活动经费怎么报销？"
    assert "**社务**\n<qqbot-cmd-input" in body
    assert "预约维修" in menu
    bot.config["ai_enabled"] = False
    assert "预约维修" not in bot.help_text(GROUP)


@pytest.mark.asyncio
async def test_rejected_quote_can_be_replaced_without_reusing_the_old_text(bot):
    answer = await bot.dispatch("ai", "他做过什么", GROUP, "u", quote="")
    rich = _markdown("ai", answer)
    assert rich and links(rich) == {"重新提问": "/问 "}
    assert "引用" in rich and "他做过什么" not in rich
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "command,prefix,suffix",
    [
        ("summary", "📊 群聊总结\n【社区动态】\n• ", ""),
        ("ai", "", "\n参考资料\nhttps://docs.nbtca.space/about/join"),
        ("schedule", "近1周的日程：\n#1 ", "\n\n发送「日程详情 序号」查看详细信息"),
    ],
)
def test_external_text_cannot_create_markdown_autolinks(command, prefix, suffix):
    body = _markdown(command, prefix + "<https://example.org/path>" + suffix)
    assert body and "<https:" not in body and "example.org/path" in body


@pytest.mark.asyncio
async def test_explicit_format_rejection_keeps_the_full_answer_and_links(observer):
    plain = "说明\n参考资料\nhttps://docs.nbtca.space/about/join"
    bot, event, post = conversation(observer, "/问 怎么入会", plain)
    post.side_effect = RuntimeError('{"code":40034011}')
    await bot.on_command(event)
    event.send.assert_awaited_once_with(plain)
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_automatic_answers_use_the_same_source_links(observer, bot):
    plugin, event, at, plain = observer
    plugin.runtime.documents = bot.runtime.documents
    bot.runtime.documents.source.load.return_value = [ORGANIZATION]
    question = event([at("bot"), plain("第16届会长是谁")])
    post = AsyncMock(return_value={"id": "response"})
    question.bot = SimpleNamespace(api=SimpleNamespace(post_group_message=post))
    question.message_obj.raw_message = SimpleNamespace(group_openid="allowed")
    await plugin.observe(question)
    assert "[组织与沿革]" in post.await_args.kwargs["markdown"]["content"]
    question.send.assert_not_awaited()
