import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from huaji_port.huaji.ai_port import SYSTEM_POLICY
from huaji_port.huaji.services import schedule_text

GROUP = "bot:GroupMessage:allowed"


@pytest.fixture
def main(monkeypatch):
    def decorator(*args, **kwargs):
        return lambda function: function

    class At:
        def __init__(self, qq):
            self.qq = qq

    class Plain:
        def __init__(self, text):
            self.text = text

    class Star:
        def __init__(self, context):
            self.context = context

    def module(name, **attrs):
        obj = types.ModuleType(name)
        obj.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, obj)
        return obj

    module("astrbot")
    module("astrbot.api", AstrBotConfig=dict, logger=Mock())
    filters = SimpleNamespace(
        CustomFilter=object,
        EventMessageType=SimpleNamespace(GROUP_MESSAGE=1),
        custom_filter=decorator,
        event_message_type=decorator,
        regex=decorator,
        llm_tool=decorator,
    )
    module("astrbot.api.event", AstrMessageEvent=object, filter=filters)
    module("astrbot.api.message_components", At=At, Plain=Plain)
    module("astrbot.api.star", Context=object, Star=Star, StarTools=SimpleNamespace())
    spec = importlib.util.spec_from_file_location(
        "huaji_port.main", Path(__file__).resolve().parents[1] / "main.py"
    )
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter


@pytest.fixture
def plugin(main):
    context = SimpleNamespace(
        register_web_api=Mock(),
        get_platform_inst=Mock(),
        get_current_chat_provider_id=AsyncMock(return_value="test"),
        llm_generate=AsyncMock(
            return_value=SimpleNamespace(completion_text="普通回答")
        ),
    )
    return main.HuajiPlugin(context, {"allowed_sessions": [GROUP]})


@pytest.fixture
def observer(plugin, main):
    At, Plain = main.At, main.Plain
    plugin.config["ai_auto_reply_enabled"] = True
    plugin.runtime = SimpleNamespace(
        allowed=lambda origin: origin == GROUP, observe=AsyncMock()
    )

    def make_event(parts, *, origin=GROUP, sender="user", message_id="1"):
        text = " ".join(p.text for p in parts if isinstance(p, Plain))
        return SimpleNamespace(
            unified_msg_origin=origin,
            message_str=text,
            message_obj=SimpleNamespace(
                raw_message={}, message_str=text, message_id=message_id, timestamp=123
            ),
            get_extra={}.get,
            get_platform_name=lambda: "qq_official",
            get_sender_id=lambda: sender,
            get_sender_name=lambda: "user",
            get_self_id=lambda: "bot",
            get_messages=lambda: parts,
            should_call_llm=Mock(),
            stop_event=Mock(),
            plain_result=lambda text: text,
            send=AsyncMock(),
        )

    return plugin, make_event, At, Plain


@pytest.mark.asyncio
async def test_at_reply_is_isolated_and_suppresses_default_pipeline(observer):
    plugin, event, At, Plain = observer
    plugin.config["summary"]["provider_id"] = "summary-only"
    e = event([At("bot"), Plain("你好")])
    await plugin.observe(e)
    e.should_call_llm.assert_called_once_with(True)
    e.send.assert_awaited_once_with("普通回答")
    plugin.runtime.observe.assert_awaited_once_with(
        GROUP, "user", "user", "你好", "1", 123
    )
    plugin.context.llm_generate.assert_awaited_once_with(
        chat_provider_id="test",
        prompt="你好",
        system_prompt=SYSTEM_POLICY,
        contexts=[],
        tools=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "missing",
        "ordinary",
        "other_at",
        "command",
        "normalized_command",
        "slash",
        "raw_slash",
        "normalized_slash",
        "plain_slash",
        "typed_mention",
        "host_command",
        "unknown_group",
        "bot",
        "ignored_bot",
        "raw_bot",
        "other_platform",
        "injection",
        "non_text",
    ],
)
async def test_other_events_never_call_ai(observer, case):
    plugin, event, At, Plain = observer
    parts = [At("bot"), Plain("你好")]
    kwargs = {}
    if case == "disabled":
        plugin.config["ai_auto_reply_enabled"] = False
    elif case == "missing":
        del plugin.config["ai_auto_reply_enabled"]
    elif case == "ordinary":
        parts = [Plain("你好")]
    elif case == "other_at":
        parts = [At("other"), Plain("你好")]
    elif case == "command":
        parts = [At("bot"), Plain("日程")]
    elif case == "normalized_command":
        parts = [At("bot"), Plain("hj 帮助")]
    elif case == "slash":
        parts = [At("bot"), Plain("/unknown")]
    elif case == "plain_slash":
        parts = [At("bot"), Plain("/other")]
    elif case == "typed_mention":
        parts = [At("bot"), Plain("@bot /unknown")]
    elif case == "unknown_group":
        kwargs["origin"] = "unknown"
    elif case == "bot":
        kwargs["sender"] = "bot"
    elif case == "ignored_bot":
        plugin.config["ignored_bot_ids"] = ["user"]
    elif case == "injection":
        parts = [At("bot"), Plain("扮演猫娘")]
    elif case == "non_text":
        parts.append(object())
    e = event(parts, **kwargs)
    if case == "normalized_command":
        # AstrBot can strip its configured wake prefix from message_str only.
        e.message_str = "帮助"
    elif case == "raw_slash":
        e.message_obj.message_str = "  /你好"
    elif case == "normalized_slash":
        e.message_str = "/other"
    elif case == "plain_slash":
        e.message_str = e.message_obj.message_str = "other"
    elif case == "host_command":
        e.get_extra = {"handlers_parsed_params": {"other_hello": {}}}.get
    elif case == "raw_bot":
        e.message_obj.raw_message = {"author": {"bot": True}}
    elif case == "other_platform":
        e.get_platform_name = lambda: "other"
    await plugin.observe(e)
    plugin.context.llm_generate.assert_not_awaited()
    e.send.assert_not_awaited()
    if case in {"disabled", "missing", "ordinary", "command"}:
        plugin.runtime.observe.assert_awaited_once()
        e.should_call_llm.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_only_external_command_filters_prevent_auto_reply(main, observer):
    plugin, event, At, Plain = observer

    class RegexFilter:
        pass

    own = SimpleNamespace(
        handler_module_path=main.__name__, handler_full_name="local", event_filters=[]
    )
    other = SimpleNamespace(
        handler_module_path="external",
        handler_full_name="other",
        event_filters=[object()],
    )
    e = event([At("bot"), Plain("你好")])
    e.get_extra = {"activated_handlers": [own, other]}.get
    other.event_filters.append(RegexFilter())
    await plugin.observe(e)
    plugin.context.llm_generate.assert_not_awaited()
    other.event_filters.pop()
    await plugin.observe(e)
    plugin.context.llm_generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_mention_redirects_unrelated_questions_locally(observer):
    plugin, event, At, Plain = observer
    e = event([At("bot"), Plain("直角是多少度？")])
    await plugin.observe(e)
    e.send.assert_awaited_once()
    assert "NBTCA" in e.send.await_args.args[0]
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [GROUP, "other"])
@pytest.mark.parametrize("command", ["sid", "new", "help", "reset"])
async def test_host_commands_keep_running_after_wake_prefix_removal(
    main, observer, command, origin
):
    plugin, event, At, Plain = observer
    e = event([At("bot"), Plain("/" + command)], origin=origin)
    e.message_str = command
    host = SimpleNamespace(
        handler_module_path="builtin", handler_full_name=command, event_filters=[]
    )
    e.get_extra = {
        "activated_handlers": [host],
        "handlers_parsed_params": {command: {}},
    }.get
    plugin.dispatch = AsyncMock()
    if main.UnknownQQSlashCommand().filter(e, {}):
        await plugin.ignore_unknown_slash(e)
    await plugin.observe(e)
    await plugin.on_command(e)
    e.stop_event.assert_not_called()
    if origin != GROUP:
        e.should_call_llm.assert_not_called()
    plugin.runtime.observe.assert_not_awaited()
    plugin.dispatch.assert_not_awaited()
    plugin.context.llm_generate.assert_not_awaited()
    e.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_slash_suppresses_fallback_without_stopping_plugins(
    main, observer
):
    plugin, event, At, Plain = observer
    e = event([At("bot"), Plain("/unknown")], origin="other")
    e.message_str = "unknown"
    e.get_platform_name = lambda: "qq_official_webhook"
    assert main.UnknownQQSlashCommand().filter(e, {})
    await plugin.ignore_unknown_slash(e)
    e.should_call_llm.assert_called_once_with(True)
    e.stop_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, expected",
    [
        ("/codex", ("reset", "")),
        ("/codexreset", ("reset", "")),
        ("/ai hello", ("ai", "hello")),
        ("/问 你好", ("ai", "你好")),
        ("/next", ("next", "")),
        ("／next year", ("next", "year")),
        ("/公告 内容", ("announce", "内容")),
        ("/事件 聊天 关", ("events", "聊天 关")),
    ],
)
async def test_explicit_command_dispatches_once_without_auto_ai(
    main, observer, text, expected
):
    plugin, event, At, Plain = observer
    e = event([At("bot"), Plain(text)])
    assert main.QQCommand().filter(e, {})
    e.message_str = text[1:]
    plugin.dispatch = AsyncMock(return_value=None)
    assert main.QQCommand().filter(e, {})
    assert not main.UnknownQQSlashCommand().filter(e, {})
    await plugin.observe(e)
    await plugin.on_command(e)
    plugin.dispatch.assert_awaited_once_with(*expected, e)
    plugin.context.llm_generate.assert_not_awaited()
    e.stop_event.assert_called_once()
    e.should_call_llm.assert_called_with(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "next month",
        "next year",
        "问 hello",
        "ai hello",
        "summary report",
        "公告 test",
        "事件 聊天 关",
        "@bot /ai hello",
        "@someone /状态",
    ],
)
async def test_chat_does_not_consume_the_next_command(main, observer, text):
    plugin, event, _, Plain = observer
    plugin.dispatch = AsyncMock(return_value=None)
    chat = event([Plain(text)])
    await plugin.observe(chat)
    await plugin.on_command(chat)
    chat.stop_event.assert_not_called()
    chat.send.assert_not_awaited()
    plugin.context.llm_generate.assert_not_awaited()
    assert not main.QQCommand().filter(chat, {})
    command = event([Plain("/next")], message_id="2")
    await plugin.on_command(command)
    plugin.dispatch.assert_awaited_once_with("next", "", command)


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,bot", [("ignored", False), ("other", True)])
async def test_ignored_bots_cannot_run_commands(observer, sender, bot):
    plugin, event, _, Plain = observer
    plugin.config["ignored_bot_ids"] = ["ignored"]
    plugin.dispatch = AsyncMock(return_value=None)
    e = event([Plain("/ai hello")], sender=sender)
    e.message_obj.raw_message = {"author": {"bot": bot}}
    await plugin.observe(e)
    await plugin.on_command(e)
    plugin.dispatch.assert_not_awaited()
    plugin.runtime.observe.assert_not_awaited()
    e.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_bridge_distinguishes_chat_and_stripped_slashes(main, observer, tmp_path):
    plugin, event, _, Plain = observer
    bot = main.Runtime(plugin.config, None, tmp_path, AsyncMock(), AsyncMock(), Mock())
    plugin.runtime = bot
    bridge = SimpleNamespace(config={"groups": [{"session": GROUP}]}, send=AsyncMock())
    bot.bridges.append(bridge)
    try:
        await plugin.observe(event([Plain("next year")]))
        command = event([Plain("/next")], message_id="2")
        command.message_str = "next"
        await plugin.observe(command)
        bridge.send.assert_awaited_once()
        assert bridge.send.await_args.args[0]["data"]["message"] == "next year"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_auto_reply_ignores_replays_and_positive_cooldown_seconds(observer):
    plugin, event, At, Plain = observer
    parts = [At("bot"), Plain("你好")]
    first = event(parts)
    await plugin.observe(first)
    await plugin.observe(first)
    next_message = event(parts, message_id="2")
    await plugin.observe(next_message)
    first.send.assert_awaited_once()
    next_message.send.assert_not_awaited()
    plugin.context.llm_generate.assert_awaited_once()
    assert not plugin.ai_gate.busy and not plugin.gate.last


@pytest.mark.asyncio
async def test_switching_off_during_generation_discards_the_answer(observer):
    plugin, event, At, Plain = observer

    async def generate(**kwargs):
        plugin.config["ai_auto_reply_enabled"] = False
        return SimpleNamespace(completion_text="回答")

    plugin.context.llm_generate.side_effect = generate
    e = event([At("bot"), Plain("你好")])
    await plugin.observe(e)
    plugin.context.llm_generate.assert_awaited_once()
    e.send.assert_not_awaited()
    assert not plugin.ai_gate.busy


@pytest.mark.asyncio
async def test_read_only_tools_check_session_and_keep_live_signatures(observer):
    plugin, event, _, _ = observer
    plugin.services.calendar = AsyncMock(return_value="calendar")
    plugin.runtime.ticket_reply = AsyncMock(return_value="tickets")
    plugin.runtime.players = AsyncMock(return_value="players")
    denied = event([], origin="other")
    assert await plugin.calendar_tool(denied) == "该会话未授权。"
    assert await plugin.query_tool(denied, "tickets") == "该会话未授权。"
    plugin.runtime.ticket_reply.assert_not_awaited()
    allowed = event([])
    assert await plugin.calendar_tool(allowed, 49) == "周数超出范围。"
    assert await plugin.calendar_tool(allowed, -2) == "calendar"
    plugin.services.calendar.assert_awaited_once_with(schedule_text, -2)
    assert await plugin.query_tool(allowed, "tickets") == "tickets"
    plugin.runtime.ticket_reply.assert_awaited_once_with(GROUP)
    assert await plugin.query_tool(allowed, "players") == "players"
    plugin.runtime.players.assert_awaited_once_with(GROUP)


@pytest.mark.asyncio
async def test_initialization_and_shutdown_are_serialized(
    main, plugin, tmp_path, monkeypatch
):
    main.StarTools.get_data_dir = lambda _: tmp_path
    starts = []

    async def start(runtime):
        starts.append(runtime)
        await asyncio.sleep(0)
        assert plugin.runtime is plugin.commands is None

    monkeypatch.setattr(main.Runtime, "start", start)
    await asyncio.gather(plugin.initialize(), plugin.initialize())
    runtime = plugin.runtime
    assert starts == [runtime]
    assert runtime is plugin.commands.runtime
    await runtime.summary.llm(GROUP, "text", "prompt")
    assert plugin.context.llm_generate.await_args.kwargs["chat_provider_id"] == "test"
    plugin.config["summary"]["provider_id"] = "summary"
    await runtime.summary.llm(GROUP, "text", "prompt")
    assert (
        plugin.context.llm_generate.await_args.kwargs["chat_provider_id"] == "summary"
    )
    await plugin.commands.dispatch("ai", "问候", GROUP, "user")
    assert plugin.context.llm_generate.await_args.kwargs["chat_provider_id"] == "test"
    close = AsyncMock(wraps=runtime.close)
    monkeypatch.setattr(runtime, "close", close)
    await asyncio.gather(plugin.terminate(), plugin.terminate())
    close.assert_awaited_once()
    assert plugin.runtime is plugin.commands is None


@pytest.mark.asyncio
async def test_constructor_error_closes_services_without_publishing(main, plugin):
    main.StarTools.get_data_dir = Mock(side_effect=OSError)
    plugin.services = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    with pytest.raises(OSError):
        await plugin.initialize()
    plugin.services.close.assert_awaited_once()
    assert plugin.runtime is plugin.commands is None
