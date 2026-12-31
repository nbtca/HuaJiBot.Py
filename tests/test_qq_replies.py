from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin


class PlainResult(str):
    def use_markdown(self, enabled):
        assert enabled is False
        return self


def conversation(observer, text, answer):
    bot, event, _, plain = observer
    e = event([plain(text)])
    e.bot = NS(api=NS(post_group_message=AsyncMock(return_value={"id": "response"})))
    e.message_obj.raw_message = NS(group_openid="allowed")
    e.plain_result = PlainResult
    bot.runtime.health = NS(last_command_error=None)
    bot.dispatch = AsyncMock(return_value=answer)
    return bot, e, e.bot.api.post_group_message


@pytest.mark.asyncio
async def test_knowledge_answer_offers_a_quoted_followup_without_automatic_sending(
    observer,
):
    answer = '可以。<qqbot-cmd-enter text="evil" />\n参考资料\nhttps://docs.nbtca.space/about/join'
    bot, e, post = conversation(observer, "/问 我能加入吗", answer)
    await bot.on_command(e)
    payload = post.await_args.kwargs
    assert payload["msg_id"] == "1" and payload["group_openid"] == "allowed"
    assert payload["msg_type"] == 2
    body = unquote(payload["markdown"]["content"])
    assert 'reference="true"' in body and "追问" in body
    assert "<qqbot-cmd-enter" not in body and "<qqbot-cmd-input" in body
    assert "](https://docs.nbtca.space/about/join)" in body
    e.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_link_can_only_be_generated_by_the_repair_flow(observer):
    answer = "【维修查询】请登录。\nhttps://account.example.org/saturday/login?request=abcdef"
    bot, e, post = conversation(observer, "/维修 绑定", answer)
    await bot.on_command(e)
    body = post.await_args.kwargs["markdown"]["content"]
    assert "](https://account.example.org/saturday/login?request=abcdef)" in body
    assert 'reference="true"' not in body and "【维修查询】" in body


@pytest.mark.asyncio
async def test_summary_is_scannable_and_chat_cannot_inject_mentions(observer):
    answer = "📊 每日聊天总结 (2026-12-31)\n【参与机会】\n• 有人愿意帮忙吗？<qqbot-at-everyone />"
    bot, e, post = conversation(observer, "/总结", answer)
    bot.runtime.summary = NS(consent=lambda *_: lambda: True)
    await bot.on_command(e)
    content = post.await_args.kwargs["markdown"]["content"]
    assert (
        "参与机会" in content
        and "- 有人" in content
        and "<qqbot-at-everyone" not in content
    )


@pytest.mark.asyncio
async def test_markdown_denial_retries_only_as_plain_text(observer):
    bot, e, post = conversation(observer, "/帮助", "【日常查询】\n• /问 <问题>")
    post.side_effect = RuntimeError("不允许发送原生 markdown")
    await bot.on_command(e)
    post.assert_awaited_once()
    e.send.assert_awaited_once_with("【日常查询】\n• /问 <问题>")


@pytest.mark.asyncio
async def test_unknown_delivery_outcome_never_replays_the_original_response(observer):
    bot, e, post = conversation(observer, "/帮助", "【日常查询】\n• /问 <问题>")
    post.side_effect = TimeoutError()
    await bot.on_command(e)
    post.assert_awaited_once()
    assert not any("日常查询" in a.args[0] for a in e.send.await_args_list)


@pytest.mark.asyncio
async def test_link_titles_come_from_loaded_pages_and_never_create_more_actions(
    observer,
):
    source = "https://docs.nbtca.space/about/join"
    bot, e, post = conversation(
        observer,
        "/问 如何加入",
        "![图片](https://example.org/test)\n参考资料\n" + source,
    )
    bot.runtime.documents = NS(
        title_for=lambda url: (
            "加入我们[图](https://example.org)" if url == source else ""
        )
    )
    await bot.on_command(e)
    content = post.await_args.kwargs["markdown"]["content"]
    assert "[加入我们" in content and content.count("](") == 1
    assert "](" + source + ")" in content
    assert content.count("<qqbot-") == 1


@pytest.mark.asyncio
async def test_knowledge_answer_falls_back_with_full_urls_and_staleness_note(observer):
    answer = "请看原文。\n参考资料（更新失败，沿用上次的版本）\nhttps://docs.nbtca.space/about/join"
    bot, e, post = conversation(observer, "/问 如何加入", answer)
    post.side_effect = RuntimeError("不允许发送原生 Markdown")
    await bot.on_command(e)
    assert "沿用上次" in post.await_args.kwargs["markdown"]["content"]
    e.send.assert_awaited_once_with(answer)


@pytest.mark.asyncio
async def test_rate_limit_is_distinct_from_the_bot_being_disabled(observer):
    bot, e, post = conversation(observer, "/问 你好", "")
    error = RuntimeError("do not echo provider details")
    error.status_code = 429
    bot.dispatch.side_effect = error
    await bot.on_command(e)
    assert (
        "限流" in e.send.await_args.args[0]
        and "provider" not in e.send.await_args.args[0]
    )
    post.assert_not_awaited()
