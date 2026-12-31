import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.commands import Commands
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin

pytestmark = pytest.mark.asyncio


@pytest.fixture
def chat(observer):
    bot, event, _, plain = observer
    bot.runtime.config = bot.config
    bot.runtime.services = bot.services
    bot.commands = Commands(bot.runtime, bot._answer)

    def ask(sender, key, text="/问 你好"):
        item = event([plain(text)], sender=sender, message_id=key)
        item.plain_result = lambda body: SimpleNamespace(
            text=body, use_markdown=lambda _: body
        )
        return item

    return bot, ask


async def test_a_slow_qq_send_does_not_hide_another_members_question(chat):
    bot, ask = chat
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_send(_):
        entered.set()
        await release.wait()

    first = ask("A", "one", "/问 他做过什么")
    first.message_obj.message = [
        SimpleNamespace(type="Reply", sender_id=0, id="", message_str="上次的回复")
    ]
    first.send.side_effect = blocked_send
    second = ask("B", "two", "/ai 你好")
    pending = asyncio.create_task(bot.on_command(first))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(bot.on_command(second), 2)
        second.send.assert_awaited_once()
        assert second.send.await_args.args[0].text == "普通回答"
        assert "引用" in first.send.await_args.args[0].text
        replay = ask("B", "two", "/ai 你好")
        await bot.on_command(replay)
        replay.send.assert_not_awaited()
        bot.context.llm_generate.assert_awaited_once()
    finally:
        release.set()
        await pending
    assert not bot.gate.busy


async def test_cooldown_and_deduplication_stay_shared_with_ordinary_commands(chat):
    bot, ask = chat
    bot.dispatch = AsyncMock(return_value=None)
    await bot.on_command(ask("A", "first", "/状态"))
    replay = ask("B", "first")
    await bot.on_command(replay)
    replay.send.assert_not_awaited()
    blocked = ask("A", "second")
    await bot.on_command(blocked)
    assert "我知道你很急" in blocked.send.await_args.args[0]
    await bot.on_command(ask("B", "third"))
    status = ask("B", "fourth", "/状态")
    await bot.on_command(status)
    assert "秒后再逝" in status.send.await_args.args[0]
    assert bot.dispatch.await_count == 2


@pytest.mark.parametrize("cooldown", [0, 10])
async def test_same_member_gets_feedback_while_their_answer_is_pending(chat, cooldown):
    bot, ask = chat
    bot.config["cooldown_seconds"] = cooldown
    entered = asyncio.Event()

    async def slow(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    bot.context.llm_generate.side_effect = slow
    pending = asyncio.create_task(bot.on_command(ask("A", "first")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        again = ask("A", "second")
        await bot.on_command(again)
        again.send.assert_awaited_once()
        assert ("秒后再逝" if cooldown else "处理") in again.send.await_args.args[0]
        await bot.on_command(again)
        again.send.assert_awaited_once()
        bot.context.llm_generate.assert_awaited_once()
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert not bot.gate.busy


async def test_queued_model_call_rechecks_access_and_local_commands_do_not_wait(chat):
    bot, ask = chat
    bot._answer_slots = asyncio.Semaphore(1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(**kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(completion_text="答复")

    bot.context.llm_generate.side_effect = slow
    first, second = ask("A", "first"), ask("B", "second")
    tasks = [asyncio.create_task(bot.on_command(first))]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(asyncio.create_task(bot.on_command(second)))
        await asyncio.sleep(0)
        assert not tasks[1].done()
        local = ask("C", "third", "/问")
        await asyncio.wait_for(bot.on_command(local), 2)
        local.send.assert_awaited_once()
        bot.runtime.allowed = lambda _: False
    finally:
        release.set()
        await asyncio.gather(*tasks)
    bot.context.llm_generate.assert_awaited_once()
    first.send.assert_not_awaited()
    second.send.assert_not_awaited()
    assert not bot.gate.busy


async def test_simultaneous_replies_keep_quotes_and_recipients_separate(chat):
    bot, ask = chat
    both = asyncio.Event()
    seen = {}

    async def generate(**kwargs):
        seen[kwargs["prompt"]] = kwargs["contexts"][0]["content"]
        if len(seen) == 2:
            both.set()
        await both.wait()
        return SimpleNamespace(completion_text=seen[kwargs["prompt"]])

    bot.context.llm_generate.side_effect = generate
    first = ask("A", "first", "/问 能再解释一下吗")
    second = ask("B", "second", "/问 详细一点")
    for item, text in ((first, "第一段"), (second, "第二段")):
        item.message_obj.message = [
            SimpleNamespace(type="Reply", sender_id="bot", message_str=text)
        ]
    async with asyncio.timeout(2):
        await asyncio.gather(bot.on_command(first), bot.on_command(second))
    assert first.send.await_args.args[0].text == "第一段"
    assert second.send.await_args.args[0].text == "第二段"
    assert not bot.gate.busy


async def test_model_capacity_is_released_on_cancellation_and_before_qq_send(chat):
    bot, ask = chat
    full, release = asyncio.Event(), asyncio.Event()
    sending, sent = asyncio.Event(), asyncio.Event()
    active = 0

    async def generate(**kwargs):
        nonlocal active
        active += 1
        try:
            if active == 3:
                full.set()
            await release.wait()
            return SimpleNamespace(completion_text="你好")
        finally:
            active -= 1

    async def slow_send(_):
        sending.set()
        await sent.wait()

    bot.context.llm_generate.side_effect = generate
    events = [ask(str(i), str(i)) for i in range(5)]
    for event in events[1:4]:
        event.send.side_effect = slow_send
    tasks = [asyncio.create_task(bot.on_command(event)) for event in events[:3]]
    try:
        await asyncio.wait_for(full.wait(), 2)
        full.clear()
        tasks.append(asyncio.create_task(bot.on_command(events[3])))
        await asyncio.sleep(0)
        assert bot.context.llm_generate.await_count == 3
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        await asyncio.wait_for(full.wait(), 2)
        release.set()
        await asyncio.wait_for(sending.wait(), 2)
        await asyncio.wait_for(bot.on_command(events[4]), 2)
        events[4].send.assert_awaited_once()
    finally:
        release.set()
        sent.set()
        await asyncio.gather(*(task for task in tasks if not task.cancelled()))
    events[0].send.assert_not_awaited()
    for event in events[1:4]:
        event.send.assert_awaited_once()
    assert not bot.gate.busy
