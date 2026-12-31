from types import SimpleNamespace

import pytest
from huaji_port.huaji.commands import Commands
from test_ai_observer import GROUP
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin


def setup_question(observer, sender="bot", text="上条回复", raw=None):
    bot, make_event, _, plain = observer
    bot.runtime.config = bot.config
    bot.runtime.services = bot.services

    bot.commands = Commands(bot.runtime, bot._generate)
    event = make_event([plain("/问 能再解释一下吗")])
    event.message_obj.message = [
        SimpleNamespace(type="Reply", sender_id=sender, message_str=text, id="r1")
    ]
    if raw is not None:
        event.message_obj.raw_message = raw
    return bot, event


@pytest.mark.asyncio
async def test_context_is_explicit_and_does_not_persist(observer):
    bot, event = setup_question(observer)
    await bot.on_command(event)
    params = bot.context.llm_generate.await_args.kwargs
    assert params["contexts"] == [{"role": "assistant", "content": "上条回复"}]
    assert params["prompt"] == "能再解释一下吗"
    assert params["tools"] is None
    await bot.commands.dispatch("ai", "你好", GROUP, "user")
    assert not bot.context.llm_generate.await_args.kwargs.get("contexts")


@pytest.mark.asyncio
async def test_official_quote_can_identify_the_bot_in_message_elements(observer):
    raw = SimpleNamespace(
        message_type=103, msg_elements=[{"id": "r1", "author": {"is_you": True}}]
    )
    bot, event = setup_question(observer, sender=0, raw=raw)
    await bot.on_command(event)
    assert (
        bot.context.llm_generate.await_args.kwargs["contexts"][0]["content"]
        == "上条回复"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sender,text",
    [("other", "私聊内容"), (0, "来源未知"), ("bot", ""), ("bot", "a" * 3001)],
)
async def test_unverified_or_unreadable_quote_stays_local(observer, sender, text):
    bot, event = setup_question(observer, sender, text)
    await bot.on_command(event)
    bot.context.llm_generate.assert_not_awaited()
    assert "引用" in event.send.await_args.args[0]
