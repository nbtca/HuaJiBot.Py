"""Run with AstrBot's Python and its app directory on sys.path; never sends QQ messages."""

import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class MemoryConfig(dict):
    saves = 0

    def save_config(self):
        self.saves += 1


async def check():
    plugin_root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "huaji_port",
        plugin_root / "__init__.py",
        submodule_search_locations=[str(plugin_root)],
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules["huaji_port"] = package
    spec.loader.exec_module(package)
    module = importlib.import_module("huaji_port.main")
    from datetime import datetime, timedelta

    from astrbot.core.message.message_event_result import MessageEventResult
    from huaji_port.huaji.services import TZ
    from huaji_port.huaji.summaries import SummaryError

    notification_api = SimpleNamespace(
        post_group_message=AsyncMock(return_value={"id": "notification-id"}),
        _http=SimpleNamespace(
            request=AsyncMock(return_value={"file_info": "uploaded-image"})
        ),
    )
    notification_platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="qq_official"),
        client=SimpleNamespace(api=notification_api),
    )
    context = SimpleNamespace(
        register_web_api=Mock(),
        send_message=AsyncMock(return_value=True),
        get_platform_inst=lambda _: notification_platform,
        get_current_chat_provider_id=AsyncMock(return_value="test-provider"),
        llm_generate=AsyncMock(
            return_value=SimpleNamespace(completion_text="test answer")
        ),
    )
    config = MemoryConfig(
        {
            "allowed_sessions": ["bot:GroupMessage:test"],
            "admin_ids": ["admin"],
            "cooldown_seconds": 0,
        }
    )
    plugin = module.HuajiPlugin(context, config)
    assert context.register_web_api.call_count == 2

    def event(text, message_id, origin="bot:GroupMessage:test", sender="user"):
        return SimpleNamespace(
            message_str=text,
            unified_msg_origin=origin,
            message_obj=SimpleNamespace(message_id=message_id, message_str=text),
            get_extra={}.get,
            get_platform_name=lambda: "qq_official",
            get_sender_id=lambda: sender,
            get_self_id=lambda: "bot",
            should_call_llm=Mock(),
            stop_event=Mock(),
            plain_result=lambda text: MessageEventResult().message(text),
            make_result=MessageEventResult,
            send=AsyncMock(),
        )

    def text_of(e):
        return e.send.await_args.args[0].get_plain_text()

    temp = tempfile.TemporaryDirectory()
    start = module.Runtime.start

    async def delayed_start(runtime):
        await asyncio.sleep(0)  # Simulate yielding while the web listener binds.
        assert plugin.runtime is plugin.commands is None
        await start(runtime)

    try:
        with (
            patch.object(
                module.StarTools, "get_data_dir", return_value=Path(temp.name)
            ),
            patch.object(
                module.Runtime, "start", autospec=True, side_effect=delayed_start
            ) as starts,
        ):
            await asyncio.gather(plugin.initialize(), plugin.initialize())
            starts.assert_awaited_once()
        command_filter = module.QQCommand()
        chat = event("next month", "chat")
        assert not command_filter.filter(chat, config)
        await plugin.on_command(chat)
        chat.stop_event.assert_not_called()
        chat.send.assert_not_awaited()
        explicit = event("/next year", "explicit")
        explicit.message_str = "next year"
        assert command_filter.filter(explicit, config)
        await plugin.on_command(explicit)
        assert text_of(explicit) == "用法：最近日程"
        e = event("帮助", "a")
        await plugin.on_command(e)
        assert e.send.await_count == 1
        context.llm_generate.assert_not_awaited()
        await plugin.on_command(e)
        assert e.send.await_count == 1
        e = event("帮助", "b", origin="other:GroupMessage:test")
        await plugin.on_command(e)
        e.send.assert_not_awaited()
        e.stop_event.assert_not_called()
        e = event("/sid", "sid", origin="other:GroupMessage:test")
        e.message_str = "sid"
        e.get_extra = {"handlers_parsed_params": {"builtin_sid": {}}}.get
        assert module.UnknownQQSlashCommand().filter(e, config)
        await plugin.ignore_unknown_slash(e)
        e.stop_event.assert_not_called()
        e.should_call_llm.assert_not_called()
        e = event("/公告 test", "c")
        await plugin.on_command(e)
        assert "管理员" in text_of(e)
        e = event("/问 hello", "d")
        await plugin.on_command(e)
        context.llm_generate.assert_awaited_once()
        assert text_of(e) == "test answer"
        assert e.send.await_args.args[0].use_markdown_ is not False
        e = event("普通聊天提到日程", "e")
        await plugin.on_command(e)
        e.send.assert_not_awaited()
        assert context.llm_generate.await_count == 1

        from astrbot.api.event import AstrMessageEvent

        e = event("总结", "summary-off")
        await plugin.on_command(e)
        e.send.assert_not_awaited()
        plugin.config["summary"].update(
            enabled=True, sessions=["bot:GroupMessage:test"], timeout_seconds=5
        )
        day = datetime.now(TZ).date() - timedelta(days=1)
        for index, (outcome, expected) in enumerate(
            (
                ("📊 每日聊天总结 (x)\n• y", "📊 每日聊天总结 (x)\n• y"),
                (None, "该日消息数量不足，未生成总结"),
                (TimeoutError(), "总结超时（5s），请稍后再试"),
                (SummaryError("AI 返回了空总结"), "总结失败：AI 返回了空总结"),
            )
        ):
            e = event("总结", f"summary-{index}")
            e.plain_result = AstrMessageEvent.plain_result.__get__(e)
            mock = AsyncMock(side_effect=[outcome])
            with patch.object(plugin.runtime.summary, "generate", mock):
                await plugin.on_command(e)
            mock.assert_awaited_once()
            assert mock.await_args.args == ("bot:GroupMessage:test", day)
            assert mock.await_args.kwargs["authorized"]()
            sent = [c.args[0] for c in e.send.await_args_list]
            assert [r.get_plain_text() for r in sent] == [
                f"收到，正在总结 {day} 的聊天记录…",
                expected,
            ]
            assert all(r.use_markdown_ is False for r in sent)
        e = event("总结", "summary-revoke")
        e.plain_result = AstrMessageEvent.plain_result.__get__(e)

        async def revoke_after_first_part(reply):
            if reply.get_plain_text().startswith("x"):
                plugin.config["summary"]["sessions"] = []

        e.send.side_effect = revoke_after_first_part
        with patch.object(
            plugin.runtime.summary, "generate", AsyncMock(return_value="x" * 4000)
        ):
            await plugin.on_command(e)
        assert e.send.await_count == 2  # acknowledgement, then the first part only
        plugin.config["summary"]["sessions"] = ["bot:GroupMessage:test"]
        plugin.config["summary"]["provider_id"] = "summary-provider"
        await plugin.runtime.summary.llm("bot:GroupMessage:test", "text", "prompt")
        assert (
            context.llm_generate.await_args.kwargs["chat_provider_id"]
            == "summary-provider"
        )
        e = event("/ai hello", "explicit-provider")
        await plugin.on_command(e)
        assert (
            context.llm_generate.await_args.kwargs["chat_provider_id"]
            == "test-provider"
        )

        calendar_text = "学习会\nhttps://meeting.tencent.com/dm/example"
        from huaji_port.huaji.services import detail_text, next_text, schedule_text

        for command, args, kwargs in (
            ("最近日程", (next_text,), {}),
            ("日程", (schedule_text, 1), {}),
            ("日程详情 2 -1", (detail_text, 2, -1), {}),
        ):
            e = event(command, command)
            e.plain_result = AstrMessageEvent.plain_result.__get__(e)
            with patch.object(
                plugin.services, "calendar", AsyncMock(return_value=calendar_text)
            ) as calendar:
                await plugin.on_command(e)
            calendar.assert_awaited_once_with(*args, **kwargs)
            e.send.assert_awaited_once()
            reply = e.send.await_args.args[0]
            assert reply.use_markdown_ is False
            assert reply.get_plain_text() == calendar_text

        async def reply(text, message_id, sender="user"):
            e = event(text, message_id, sender=sender)
            await plugin.on_command(e)
            assert e.send.await_args.args[0].use_markdown_ is False
            return text_of(e)

        plugin.config["cooldown_seconds"] = 10
        first = await reply("状态", "cd1", "cooldown-user")
        assert first.startswith("滑稽插件")
        assert await reply("状态", "cd2", "cooldown-user") == (
            "我知道你很急，但是你先别急，10秒后再逝"
        )
        plugin.config["cooldown_seconds"] = 0

        plugin.config["tickets_enabled"] = True
        plugin.config["repair"]["reminder_sessions"] = ["bot:GroupMessage:test"]
        ticket = {
            "eventId": 629,
            "status": "open",
            "model": "acer",
            "problem": "清灰",
            "last_activity": datetime.now(TZ),
        }
        e = event("工单", "tk-card")
        with patch.object(plugin.runtime, "tickets", AsyncMock(return_value=[ticket])):
            await plugin.on_command(e)
        card = e.send.await_args.args[0]
        assert card.use_markdown_ is False
        assert card.get_plain_text() == "去处理：https://nbtca.space/repair/admin"
        (image,) = [c for c in card.chain if type(c).__name__ == "Image"]
        assert Path(image.path).parent == plugin.runtime.card_directory
        e = event("工单", "tk-text")
        e.send.side_effect = [ConnectionError(), None]
        with patch.object(plugin.runtime, "tickets", AsyncMock(return_value=[ticket])):
            await plugin.on_command(e)
        assert "\n  #629 acer · 清灰" in text_of(e)
        plugin.config["tickets_enabled"] = False

        assert await reply("事件", "ev0") == "未找到群 test 的配置"
        plugin.config["minecraft_clients"] = [
            {"groups": [{"session": "bot:GroupMessage:test", "disabled_events": []}]}
        ]
        assert (await reply("事件", "ev1")).startswith(
            "类型 可选：加入, 聊天, 死亡, 进度\n当前状态：\n    加入：开启"
        )
        assert await reply("事件 聊天", "ev2") == (
            "状态 可选：true、false\n当前聊天状态：True"
        )
        assert (
            await reply("/事件 聊天 关", "ev3")
            == "只有机器人管理员可以修改事件转发设置"
        )
        assert (
            await reply("/事件 聊天 关", "ev4", "admin") == "已 关闭 事件 聊天 的转发"
        )
        assert "    聊天：关闭" in await reply("事件", "ev5")
        plugin.config["minecraft_clients"] = []

        from PIL import Image

        image = plugin.runtime.card_directory / "smoke.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16)).save(image)
        today = str(datetime.now(TZ).date())
        with (
            patch.object(
                plugin.runtime.news, "refresh", AsyncMock(return_value={today: "news"})
            ),
            patch.object(
                plugin.runtime.news, "card", AsyncMock(return_value=str(image))
            ),
        ):
            e = event("/资讯", "news-card")
            await plugin.on_command(e)
            e.send.assert_awaited_once()
            card = e.send.await_args.args[0]
            assert card.use_markdown_ is False
            assert card.get_plain_text() == f"https://daily.juya.uk/issues/{today}/"
            assert [c.path for c in card.chain if type(c).__name__ == "Image"] == [
                str(image)
            ]
            e = event("/早报", "news-fallback")
            e.send.side_effect = [ConnectionError(), None]
            await plugin.on_command(e)
            assert text_of(e) == "news"

        plugin.runtime.enqueue(
            "github:smoke",
            "bot:GroupMessage:test",
            "GitHub test",
            payload={"image": str(image)},
        )
        await plugin.runtime.delivery_once()
        context.send_message.assert_not_awaited()
        notification_api.post_group_message.assert_awaited_once_with(
            group_openid="test",
            msg_type=7,
            content="GitHub test",
            media={"file_info": "uploaded-image"},
        )
        assert plugin.runtime.store.counts() == {"sent": 1}
        assert plugin.runtime.health.last_receipt is not None
        notification_api.post_group_message.return_value = {}
        plugin.runtime.enqueue("missing-receipt", "bot:GroupMessage:test", "retry")
        await plugin.runtime.delivery_once()
        assert plugin.runtime.store.counts() == {"sent": 1, "pending": 1}
        import astrbot.api.web as web

        with patch.object(web, "request", SimpleNamespace(username=None)):
            assert (await plugin.panel_read()).status_code == 401
            assert (await plugin.panel_save()).status_code == 401
        with patch.object(web, "request", SimpleNamespace(username="admin")):
            response = await plugin.panel_read()
            assert response.status_code == 200
            snapshot = json.loads(response.body)
        payload = {"revision": snapshot["revision"], "rules": snapshot["rules"]}
        request = SimpleNamespace(
            username="admin", body=AsyncMock(return_value=json.dumps(payload).encode())
        )
        with patch.object(web, "request", request):
            assert (await plugin.panel_save()).status_code == 200
            assert config.saves == 1
            assert (await plugin.panel_save()).status_code == 409
        request.body.return_value = b"invalid json"
        with patch.object(web, "request", request):
            assert (await plugin.panel_save()).status_code == 400
        request.body.return_value = b"x" * (256 * 1024 + 1)
        with patch.object(web, "request", request):
            assert (await plugin.panel_save()).status_code == 413
        from huaji_port.huaji.qq_delivery import QQGroupDelivery

        api = SimpleNamespace(
            post_group_message=AsyncMock(return_value={"id": "join/test"}),
            _http=SimpleNamespace(request=AsyncMock(return_value=None)),
        )
        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="qq_official"),
            client=SimpleNamespace(api=api),
        )
        delivery = QQGroupDelivery(SimpleNamespace(get_platform_inst=lambda _: adapter))
        assert await delivery.send("bot:GroupMessage:group", "joined") == ["join/test"]
        await delivery.recall("bot:GroupMessage:group", "join/test")
        route = api._http.request.await_args.args[0]
        assert (
            route.method == "DELETE" and route.parameters["message_id"] == "join%2Ftest"
        )
        assert route.parameters["group_openid"] == "group"
        with patch.object(
            plugin.services, "calendar", AsyncMock(side_effect=RuntimeError)
        ):
            e = event("/schedule", "command-failure")
            await plugin.on_command(e)
            assert "服务暂时不可用" in text_of(e)
            assert plugin.runtime.health.last_command_error is not None
    finally:
        await plugin.terminate()
        temp.cleanup()
    assert plugin.runtime is plugin.commands is None
    print("AstrBot runtime smoke checks passed; no real network/model/message calls.")


if __name__ == "__main__":
    asyncio.run(check())
