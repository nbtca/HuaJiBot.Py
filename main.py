import asyncio
import math
import time
from datetime import datetime, timedelta

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .huaji import VERSION
from .huaji.business import PORTAL_URL
from .huaji.configuration import normalize
from .huaji.push_rules import PushRulesPanel, RulesConflict
from .huaji.qq_delivery import QQGroupDelivery
from .huaji.routing import PATTERN, Gate, parse_command
from .huaji.runtime import Runtime
from .huaji.services import (
    TZ,
    WEEK_RANGE,
    Services,
    detail_text,
    next_text,
    schedule_text,
)
from .huaji.summaries import SummaryError


def parse_weeks(text):
    """Return the week count, or the reply text for invalid input."""
    try:
        weeks = int(text or "1")
    except ValueError:
        return "参数错误"
    low, high = WEEK_RANGE
    if not low <= weeks <= high:
        return f"超出范围 [{low},{high}] "
    return weeks


HELP = """【日常查询】
• 日程 [周数] (schedule)：查看社团日程，默认未来 1 周，负数查过去
• 最近日程 (next)：查看最近一次日程详细信息
• 日程详情 <序号> [周数] (detail)：查看日程列表中指定序号的详细信息
• 工单 (tickets)：查看进行中的维修工单
• 总结 [今天|昨天|前天] (summary)：生成群聊总结，默认昨天
• 问 <问题> / ai <问题>：向 AI 提问
• 早报：查看橘鸦 AI 早报

【管理与其他】
• 公告 <内容> (announce)：发布本群文本公告（仅管理员）
• 状态 (status)：查看插件运行状态
• 帮助 (help)：查看本帮助

直接发送命令即可，也支持 / 前缀。"""

MINECRAFT_HELP = """【Minecraft】
• 查询 (mc)：查看服务器在线玩家与状态
• 事件 (events)：查看游戏事件转发开关
• 事件 <加入|聊天|死亡|进度> <开|关>：开关游戏事件（仅管理员）
• 帮助 (help)：查看本帮助

直接发送命令即可，也支持 / 前缀。"""


class UnknownQQSlashCommand(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if event.get_platform_name() not in {"qq_official", "qq_official_webhook"}:
            return False
        # AstrBot strips the wake prefix from event.message_str before filters run.
        text = event.message_obj.message_str.lstrip()
        return text.startswith("/") and parse_command(text) is None


class HuajiPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = normalize(config)
        self.services = Services(self.config)
        self.gate = Gate()
        self.runtime = None
        self.panel = PushRulesPanel(self, config)
        context.register_web_api(
            "/astrbot_plugin_huaji/rules", self.panel_read, ["GET"], "读取推送规则"
        )
        context.register_web_api(
            "/astrbot_plugin_huaji/rules/save",
            self.panel_save,
            ["POST"],
            "保存推送规则",
        )

    async def panel_read(self):
        from astrbot.api.web import error_response, json_response, request

        if not request.username:
            return error_response("请先登录 AstrBot", status_code=401)
        return json_response(
            self.panel.snapshot(), headers={"Cache-Control": "no-store"}
        )

    async def panel_save(self):
        from astrbot.api.web import error_response, json_response, request

        if not request.username:
            return error_response("请先登录 AstrBot", status_code=401)
        body = await request.body()
        if len(body) > 256 * 1024:
            return error_response("规则内容超过 256 KB", status_code=413)
        try:
            import json

            payload = json.loads(body)
            snapshot = await self.panel.save(payload)
        except RulesConflict as exc:
            return error_response(str(exc), status_code=409)
        except (ValueError, TypeError, KeyError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:
            logger.warning(f"推送规则保存失败：{type(exc).__name__}")
            return error_response("保存失败，请检查日志后重试", status_code=500)
        return json_response(snapshot, headers={"Cache-Control": "no-store"})

    async def initialize(self):
        await self.services.start()
        qq_delivery = QQGroupDelivery(self.context)

        async def send(origin, text):
            receipts = await qq_delivery.send(origin, text)
            logger.info("QQ notification receipt: %s %s", origin, receipts)
            return True

        async def send_media(origin, text, image):
            receipts = await qq_delivery.send(origin, text, image)
            logger.info("QQ notification receipt: %s %s", origin, receipts)
            return True

        async def llm(origin, text, prompt):
            provider = self.config["summary"][
                "provider_id"
            ] or await self.context.get_current_chat_provider_id(umo=origin)
            response = await self.context.llm_generate(
                chat_provider_id=provider, prompt=text, system_prompt=prompt
            )
            return response.completion_text or ""

        self.runtime = Runtime(
            self.config,
            self.services,
            StarTools.get_data_dir("astrbot_plugin_huaji"),
            send,
            llm,
            logger.warning,
            send_media=send_media,
            send_receipt=qq_delivery.send,
            recall=qq_delivery.recall,
        )
        try:
            await self.runtime.start()
        except BaseException:
            self.runtime = None
            await self.services.close()
            raise
        logger.info("滑稽插件已启动：命令关键词匹配，不启用随机回复。")

    @filter.custom_filter(UnknownQQSlashCommand, priority=300)
    async def ignore_unknown_slash(self, event: AstrMessageEvent):
        event.should_call_llm(False)
        event.stop_event()

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=200)
    async def observe(self, event: AstrMessageEvent):
        if (
            event.get_platform_name() not in {"qq_official", "qq_official_webhook"}
            or not self.runtime
        ):
            return
        if not self.runtime.allowed(event.unified_msg_origin):
            return
        if not event.is_at_or_wake_command:
            event.should_call_llm(False)
        sender = str(event.get_sender_id())
        raw = getattr(event.message_obj, "raw_message", None)
        author = (
            raw.get("author", {})
            if isinstance(raw, dict)
            else getattr(raw, "author", None)
        )
        bot_flag = (
            author.get("bot", False)
            if isinstance(author, dict)
            else getattr(author, "bot", False)
        )
        try:
            await self.runtime.observe(
                event.unified_msg_origin,
                sender,
                event.get_sender_name(),
                event.message_str,
                str(getattr(event.message_obj, "message_id", "") or ""),
                float(getattr(event.message_obj, "timestamp", None) or time.time()),
                sender == str(event.get_self_id())
                or bool(bot_flag)
                or sender in self.config.get("ignored_bot_ids", []),
            )
        except Exception as exc:
            logger.warning(f"滑稽后台消息处理失败：{type(exc).__name__}")

    @filter.regex(PATTERN, priority=100)
    async def on_command(self, event: AstrMessageEvent):
        """复用 HuaJiBot 的命令词和别名；命中后才执行业务。"""
        if event.get_platform_name() not in {"qq_official", "qq_official_webhook"}:
            return
        parsed = parse_command(event.message_str)
        if parsed is None:
            return
        origin = event.unified_msg_origin
        # Empty allowlist means no access. Use UMO, never a display QQ group number.
        if origin not in self.config.get("allowed_sessions", []):
            event.stop_event()
            return
        if str(event.get_sender_id()) == str(event.get_self_id()):
            event.stop_event()
            return
        event.should_call_llm(False)
        event.stop_event()
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        wait = self.gate.enter(
            origin,
            event.get_sender_id(),
            message_id,
            max(0, int(self.config.get("cooldown_seconds", 10))),
        )
        if wait is None:
            return
        if wait is not True:
            await event.send(
                event.plain_result(
                    f"我知道你很急，但是你先别急，{math.ceil(wait)}秒后再逝"
                ).use_markdown(False)
            )
            return
        try:
            command, argument = parsed
            started = time.perf_counter()
            # Summaries enforce their own timeout and report it to the group.
            async with asyncio.timeout(None if command == "summary" else 90):
                result = await self.dispatch(command, argument, event)
            if result is None:
                return
            dispatched = time.perf_counter()
            # Send before returning, so stop_event cannot suppress the response.
            if len(result) > 15000:
                result = "结果超过单次回复上限，请缩小查询范围。"
            for offset in range(0, len(result), 3000):
                reply = event.plain_result(result[offset : offset + 3000])
                if command != "ai":
                    reply.use_markdown(False)
                await event.send(reply)
            logger.info(
                "huaji command %s: dispatch %.0f ms, send %.0f ms",
                command,
                (dispatched - started) * 1000,
                (time.perf_counter() - dispatched) * 1000,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate third-party provider failures
            # Do not log URLs, tokens, prompts or exception bodies.
            logger.warning(f"滑稽插件命令失败：{type(exc).__name__}")
            await event.send(
                event.plain_result("服务暂时不可用，请稍后再试或联系管理员检查配置。")
            )
        finally:
            self.gate.leave(origin)

    def minecraft_rules(self, origin):
        return [
            r
            for c in self.config.get("minecraft_clients", [])
            for r in c.get("groups", [])
            if r.get("session") == origin
        ]

    def help_text(self, origin):
        return MINECRAFT_HELP if self.minecraft_rules(origin) else HELP

    async def dispatch(self, command, argument, event):
        if command == "news":
            news = getattr(self.runtime, "news", None)
            if not news:
                return "AI 资讯未启用"

            async def reply_news(path, caption):
                return await event.send(
                    event.make_result()
                    .message(caption)
                    .file_image(path)
                    .use_markdown(False)
                )

            return await news.command(argument, reply_news)
        if command == "help":
            return self.help_text(event.unified_msg_origin)
        if command == "status":
            return (
                f"滑稽插件 v{VERSION}\n命令关键词触发；随机回复关闭\n通知队列："
                + str(self.runtime.store.counts() if self.runtime else {})
            )
        if command == "schedule":
            weeks = parse_weeks(argument)
            if isinstance(weeks, str):
                return weeks
            return await self.services.calendar(schedule_text, weeks)
        if command == "next":
            if argument:
                return "用法：最近日程"
            return await self.services.calendar(next_text)
        if command == "detail":
            index, _, rest = argument.partition(" ")
            if not index.lstrip("-").isdigit():
                return "请提供日程序号，例如：日程详情 2"
            weeks = parse_weeks(rest.strip())
            if isinstance(weeks, str):
                return weeks
            return await self.services.calendar(detail_text, int(index), weeks)
        if command == "tickets":
            if argument:
                return "用法：工单"

            async def reply_card(path):
                await event.send(
                    event.make_result()
                    .message(f"去处理：{PORTAL_URL}")
                    .file_image(path)
                    .use_markdown(False)
                )

            return await self.runtime.ticket_reply(event.unified_msg_origin, reply_card)
        if command == "mc":
            if argument:
                return "用法：查询"
            result = await self.runtime.players(event.unified_msg_origin)
            return result if result is not None else await self.services.minecraft()
        if command == "events":
            return self.events(argument, event)
        if command == "summary":
            cfg = self.config["summary"]
            if not cfg["enabled"] or event.unified_msg_origin not in cfg["sessions"]:
                return None
            days = {"": 1, "昨天": 1, "今天": 0, "前天": 2}
            if argument not in days:
                return "用法：总结 [今天|昨天|前天]"
            day = datetime.now(TZ).date() - timedelta(days=days[argument])
            ack = event.plain_result(f"收到，正在总结 {day} 的聊天记录…")
            ack.use_markdown(False)
            await event.send(ack)
            try:
                result = await self.runtime.summary.generate(
                    event.unified_msg_origin, day
                )
            except TimeoutError:
                return f"总结超时（{cfg['timeout_seconds']}s），请稍后再试"
            except SummaryError as exc:
                return f"总结失败：{exc}"
            return result or "该日消息数量不足，未生成总结"
        if command == "announce":
            if str(event.get_sender_id()) not in self.config.get("admin_ids", []):
                return "只有配置的机器人管理员可以发布公告。"
            return (
                "【群公告】\n" + argument[:1500]
                if argument
                else "用法：公告 内容（发送普通消息，不修改 QQ 群公告栏）"
            )
        if command == "ai":
            if not self.config.get("ai_enabled", True):
                return "AI 入口已关闭。"
            if not argument:
                return "用法：问 问题"
            if len(argument) > 2000:
                return "问题请限制在 2000 字以内。"
            provider = await self.context.get_current_chat_provider_id(
                umo=event.unified_msg_origin
            )
            reply = await self.context.llm_generate(
                chat_provider_id=provider,
                prompt=argument,
                system_prompt=self.config.get("ai_system_prompt", "请用简洁中文回答。"),
            )
            return reply.completion_text or "模型未返回文本。"
        return self.help_text(event.unified_msg_origin)

    def events(self, argument, event):
        types = {
            "加入": "JoinLeft",
            "聊天": "Chat",
            "死亡": "PlayerDeath",
            "进度": "PlayerAchievement",
        }
        toggles = {
            "开": True,
            "开启": True,
            "on": True,
            "true": True,
            "关": False,
            "关闭": False,
            "off": False,
            "false": False,
        }
        origin = event.unified_msg_origin
        rules = self.minecraft_rules(origin)
        if not rules:
            return f"未找到群 {origin.rsplit(':', 1)[-1]} 的配置"
        disabled = set(self.runtime.disabled_events(rules[0]))
        name, _, state = argument.partition(" ")
        if not name:
            status = "\n".join(
                f"    {label}：{'关闭' if value in disabled else '开启'}"
                for label, value in types.items()
            )
            return f"类型 可选：{', '.join(types)}\n当前状态：\n{status}"
        if name not in types:
            return f"类型 可选：{', '.join(types)}"
        enabled = toggles.get(state.strip().lower())
        if enabled is None:
            current = types[name] not in disabled
            return f"状态 可选：true、false\n当前{name}状态：{current}"
        if str(event.get_sender_id()) not in self.config.get("admin_ids", []):
            return "只有机器人管理员可以修改事件转发设置"
        if enabled:
            disabled.discard(types[name])
        else:
            disabled.add(types[name])
        for rule in rules:
            self.runtime.store.set(self.runtime.event_key(rule), sorted(disabled))
        return f"已 {'开启' if enabled else '关闭'} 事件 {name} 的转发"

    @filter.llm_tool(name="huaji_calendar")
    async def calendar_tool(self, event: AstrMessageEvent, weeks: int = 1) -> str:
        """查询社团日程；此工具只读，不创建或修改日程。

        Args:
            weeks(number): 要查询的周数，负数查询过去，范围 -128 到 48。
        """
        if not self.runtime or not self.runtime.allowed(event.unified_msg_origin):
            return "该会话未授权。"
        if not isinstance(weeks, int) or isinstance(parse_weeks(str(weeks)), str):
            return "周数超出范围。"
        return await self.services.calendar(schedule_text, weeks)

    @filter.llm_tool(name="huaji_query")
    async def query_tool(self, event: AstrMessageEvent, kind: str) -> str:
        """查询维修工单或游戏服务器玩家；不会更改工单和服务器。

        Args:
            kind(string): tickets 查询维修工单，players 查询在线玩家。
        """
        if not self.runtime or not self.runtime.allowed(event.unified_msg_origin):
            return "该会话未授权。"
        if kind == "tickets":
            return (
                await self.runtime.ticket_reply(event.unified_msg_origin)
                or "本群未开启工单查询。"
            )
        if kind == "players":
            return (
                await self.runtime.players(event.unified_msg_origin)
                or await self.services.minecraft()
            )
        return "功能未启用或类型不支持。"

    async def terminate(self):
        if self.runtime:
            await self.runtime.close()
            self.runtime = None
        await self.services.close()
