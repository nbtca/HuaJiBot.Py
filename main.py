"""AstrBot entry point for QQ events, web APIs and model tools."""

import asyncio
import json
import math
import re
import time
from functools import partial

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star, StarTools

from .huaji import REVISION, VERSION
from .huaji.ai_port import (
    CONVERSATION_POLICY,
    guarded_reply,
    request_notice,
)
from .huaji.commands import Commands
from .huaji.configuration import normalize
from .huaji.documents import answer_question, record_query
from .huaji.message_text import message_parts
from .huaji.public_roles import is_office_question
from .huaji.push_rules import PushRulesPanel, RulesConflict
from .huaji.qq_delivery import QQGroupDelivery
from .huaji.qq_replies import quote_body, safe_text, send_rich
from .huaji.repair_access import contains_repair
from .huaji.routing import Gate, is_slash_command, parse_command, parse_weeks
from .huaji.runtime import Runtime
from .huaji.services import Services, schedule_text
from .huaji.weather import FORECAST_CREDIT

QQ_PLATFORMS = {"qq_official", "qq_official_webhook"}
COMMAND_FILTERS = {"CommandFilter", "CommandGroupFilter", "RegexFilter"}


def _has_host_command(event):
    # AstrBot 4.29.4 populates these after filtering. Even /sid has an entry
    # with empty parameters. Ordinary group listeners are not commands.
    params = event.get_extra("handlers_parsed_params") or {}
    handlers = event.get_extra("activated_handlers")
    if handlers is None:
        return bool(params)
    for handler in handlers:
        if handler.handler_module_path == __name__:
            continue
        if handler.handler_full_name in params:
            return True
        # Match AstrBot's command category without importing private SDK modules.
        if any(type(f).__name__ in COMMAND_FILTERS for f in handler.event_filters):
            return True
    return False


def _slash_text(event):
    # AstrBot can strip a wake prefix from message_str before filters run.
    for text in (getattr(event.message_obj, "message_str", ""), event.message_str):
        if text and is_slash_command(text):
            return text
    return None


def _command(event):
    if event.get_platform_name() not in QQ_PLATFORMS:
        return None
    return parse_command(_slash_text(event) or event.message_str)


def _bot_quote(event):
    """Return None for no reference and an empty string for an unverifiable quote."""
    message = event.message_obj
    for part in getattr(message, "message", None) or ():
        if getattr(part, "type", None) != "Reply":
            continue
        sender = str(getattr(part, "sender_id", "") or "")
        self_id = str(event.get_self_id() or "")
        if sender and sender != "0":
            trusted = sender == self_id and self_id not in {
                "qq_official",
                "unknown_selfid",
            }
        else:
            # The QQ adapter can omit Reply.sender_id even when the raw quote has an author.
            raw = message.raw_message
            elements = getattr(raw, "msg_elements", None)
            item = elements[0] if isinstance(elements, list) and elements else None
            author = item.get("author") if isinstance(item, dict) else None
            trusted = (
                str(getattr(raw, "message_type", "")) == "103"
                and isinstance(author, dict)
                and author.get("is_you") is True
                and str(item.get("id") or item.get("message_id") or "") == str(part.id)
                and bool(part.id)
            )
        text = quote_body(part.message_str or "")
        return (
            text if trusted and len(text) <= 3000 and not contains_repair(text) else ""
        )
    return None


class QQCommand(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        return _command(event) is not None


class UnknownQQSlashCommand(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if event.get_platform_name() not in QQ_PLATFORMS:
            return False
        text = _slash_text(event)
        return text is not None and parse_command(text) is None


class HuajiPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = normalize(config)
        self.services = Services(self.config)
        self.gate = Gate()
        self.ai_gate = Gate()
        self._answer_slots = asyncio.Semaphore(3)
        self.authorization_gate = Gate()
        self._lifecycle = asyncio.Lock()
        self.runtime = self.commands = None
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

    async def _generate(
        self, origin, text, prompt, *, provider_id="", isolated=False, quote=None
    ):
        provider = provider_id or await self.context.get_current_chat_provider_id(
            umo=origin
        )
        started = time.perf_counter()
        try:
            response = await self.context.llm_generate(
                chat_provider_id=provider,
                prompt=text,
                system_prompt=prompt,
                tools=None,
                contexts=[{"role": "assistant", "content": quote}] if quote else [],
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            status = status if type(status) is int and 100 <= status <= 599 else "-"
            logger.warning(
                f"huaji generation failed: {type(exc).__name__} "
                f"status={status} elapsed={time.perf_counter() - started:.2f}s"
            )
            raise
        return response.completion_text or ""

    async def _answer(self, origin, text, prompt, **options):
        runtime = self.runtime
        async with self._answer_slots:
            if runtime is not self.runtime or (runtime and not runtime.allowed(origin)):
                return ""
            return await self._generate(
                origin, text, prompt + "\n" + CONVERSATION_POLICY, **options
            )

    async def initialize(self):
        async with self._lifecycle:
            if self.runtime is None:
                await self._start_runtime()

    async def _start_runtime(self):
        qq_delivery = QQGroupDelivery(self.context)

        async def send(origin, text, image=None):
            receipts = await qq_delivery.send(origin, text, image)
            runtime.health.last_receipt = time.time()
            logger.info("QQ notification receipt received")
            return receipts

        async def llm(origin, text, prompt):
            return await self._generate(
                origin, text, prompt, provider_id=self.config["summary"]["provider_id"]
            )

        backup = self.config["news"]["fallback_provider_id"].strip()

        async def news_fallback(origin, text, prompt):
            primary = self.config["summary"]["provider_id"] or (
                await self.context.get_current_chat_provider_id(umo=origin)
            )
            if primary == backup:
                raise ValueError("Duplicate news provider")
            return await self._generate(
                origin, text, prompt, provider_id=backup, isolated=True
            )

        try:
            await self.services.start()
            runtime = Runtime(
                self.config,
                self.services,
                StarTools.get_data_dir("astrbot_plugin_huaji"),
                send,
                llm,
                logger.warning,
                send_media=send,
                send_receipt=send,
                platform=self.context.get_platform_inst,
                recall=qq_delivery.recall,
                news_fallback=news_fallback if backup else None,
            )
            await runtime.start()
        except BaseException:
            await self.services.close()
            raise
        self.runtime = runtime
        self.commands = Commands(runtime, self._answer)
        logger.info("滑稽插件 v%s 已启动，构建 %s。", VERSION, REVISION)

    @filter.custom_filter(UnknownQQSlashCommand, priority=300)
    async def ignore_unknown_slash(self, event: AstrMessageEvent):
        # Suppress only the fallback. Never stop another plugin's handler.
        if not _has_host_command(event):
            event.should_call_llm(True)

    def _is_bot(self, event, sender):
        if sender == str(event.get_self_id()) or sender in self.config.get(
            "ignored_bot_ids", []
        ):
            return True
        raw = getattr(event.message_obj, "raw_message", None)
        author = (
            raw.get("author") if isinstance(raw, dict) else getattr(raw, "author", None)
        )
        return (
            author.get("bot", False)
            if isinstance(author, dict)
            else getattr(author, "bot", False)
        )

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=200)
    async def observe(self, event: AstrMessageEvent):
        runtime = self.runtime
        if event.get_platform_name() not in QQ_PLATFORMS or not runtime:
            return
        if "确认" in event.message_str and (
            repairs := getattr(runtime, "repairs", None)
        ):
            parsed = _command(event)
            if parsed and parsed[0] == "repair" and parsed[1].startswith("确认 "):
                repairs.discard_exposed(
                    parsed[1], event.unified_msg_origin, str(event.get_sender_id())
                )
            else:
                repairs.discard_exposed(event.message_str)
        if not runtime.allowed(event.unified_msg_origin):
            return
        # AstrBot 4.29.4 uses True to suppress its default LLM pipeline.
        # Do not allow it to bypass the separate opt-in AI reply guard.
        event.should_call_llm(True)
        if _has_host_command(event):
            return
        slash = _slash_text(event)
        parsed = parse_command(slash or event.message_str)
        if slash and not parsed:
            return
        if contains_repair(slash or event.message_str) or any(
            getattr(part, "type", None) == "Reply"
            and contains_repair(getattr(part, "message_str", "") or "")
            for part in getattr(event.message_obj, "message", None) or ()
        ):
            return
        sender = str(event.get_sender_id())
        if self._is_bot(event, sender):
            return
        origin = event.unified_msg_origin
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        text = None
        if not parsed and self._auto_reply_allowed(runtime, origin):
            text = self._mentioned_question(event)
        question = parsed[1] if parsed and parsed[0] == "ai" else text
        if not question or not (
            len(question) > 2000
            or request_notice(question)
            or record_query(question)
            or is_office_question(question)
        ):
            try:
                await runtime.observe(
                    origin,
                    sender,
                    event.get_sender_name(),
                    slash or event.message_str,
                    message_id,
                    float(getattr(event.message_obj, "timestamp", None) or time.time()),
                )
            except Exception as exc:
                logger.warning(f"滑稽后台消息处理失败：{type(exc).__name__}")
        if not text or not self._auto_reply_allowed(runtime, origin):
            return
        if self.ai_gate.enter(origin, sender, message_id, 10) is not True:
            return
        try:
            generate = partial(
                answer_question, runtime, self._generate, origin, isolated=True
            )
            answer = await guarded_reply(text, generate, enabled=True)
            if answer and self._auto_reply_allowed(runtime, origin):
                if not await send_rich(
                    event, "ai", answer, getattr(runtime, "documents", None)
                ):
                    await event.send(event.plain_result(safe_text(answer)))
        except Exception as exc:
            logger.warning(f"滑稽自动回复失败：{type(exc).__name__}")
        finally:
            self.ai_gate.leave(origin)

    @staticmethod
    def _mentioned_question(event):
        parts = event.get_messages()
        if not parts or not all(isinstance(part, (At, Plain)) for part in parts):
            return
        self_id = str(event.get_self_id())
        if not any(isinstance(part, At) and str(part.qq) == self_id for part in parts):
            return
        text = " ".join(part.text for part in parts if isinstance(part, Plain)).strip()
        # A slash command addressed to someone else isn't a question for our model.
        if (
            parse_command(text)
            or is_slash_command(text)
            or re.match(r"@\S+\s+[/／]", text)
        ):
            return
        return text

    def _auto_reply_allowed(self, runtime, origin):
        return (
            self.config.get("ai_auto_reply_enabled") is True
            and self.runtime is runtime
            and runtime.allowed(origin)
        )

    @filter.custom_filter(QQCommand, priority=100)
    async def on_command(self, event: AstrMessageEvent):
        parsed = _command(event)
        if parsed is None:
            return
        origin = event.unified_msg_origin
        # Empty allowlist means no access. Use UMO, never a display QQ group number.
        runtime = self.runtime
        if not runtime or not runtime.allowed(origin):
            if parsed[0] == "repair" and (repairs := getattr(runtime, "repairs", None)):
                repairs.discard_exposed(parsed[1])
            if not _has_host_command(event):
                event.should_call_llm(True)
            return
        # Preserve explicit questions in allowed sessions.
        if parsed[0] != "ai" and _has_host_command(event):
            return
        sender = str(event.get_sender_id())
        if self._is_bot(event, sender):
            event.stop_event()
            return
        event.should_call_llm(True)
        event.stop_event()
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        command, argument = parsed
        if command == "repair" and any(
            not isinstance(part, (At, Plain))
            or (isinstance(part, At) and str(part.qq) != str(event.get_self_id()))
            for part in event.get_messages()
        ):
            return
        # A slow query must never block the member who wants to revoke its grant.
        authorization = command == "repair" and (
            argument in {"退出", "解绑"} or argument.startswith("确认 ")
        )
        gate = self.authorization_gate if authorization else self.gate
        slot = (origin, sender, argument.split()[0]) if authorization else origin
        if command in {"bind", "verify_binding"}:
            slot = (origin, sender, command)
        elif command == "help":
            # Opening help must not use or reset the next action's cooldown.
            slot = (origin, sender, "help")
        elif command in {"tickets", "news"} and argument == "文字":
            slot = (origin, sender, "text")
        elif command == "detail":
            slot = (origin, sender, "detail")
        # Questions share ordinary cooldowns and message IDs, but not a group-wide lock.
        busy_key = (origin, sender, "ai") if command == "ai" else slot
        wait = gate.enter(
            slot,
            sender,
            message_id,
            0
            if authorization or command == "help"
            else max(0, int(self.config.get("cooldown_seconds", 10))),
            busy_key=busy_key,
        )
        if wait is None:
            return
        if wait is not True:
            message = (
                "上一条请求还在处理，稍后再试吧。"
                if wait is False
                else f"我知道你很急，但是你先别急，{math.ceil(wait)}秒后再逝"
            )
            await event.send(event.plain_result(message).use_markdown(False))
            return
        try:
            started = time.perf_counter()
            can_send = (
                runtime.summary.consent(origin, runtime.allowed)
                if command == "summary"
                else None
            )
            # Summaries enforce their own timeout and report it to the group.
            async with asyncio.timeout(None if command == "summary" else 90):
                result = await self.dispatch(command, argument, event)
            if result is None:
                return
            dispatched = time.perf_counter()
            # Send before returning, so stop_event cannot suppress the response.
            # The summary acknowledgement uses one of the five passive replies.
            budget = 4 if command == "summary" else 5
            parts = (
                message_parts(safe_text(result), 3000)
                if len(result) <= budget * 3000
                else []
            )
            if len(parts) > budget:
                parts = message_parts(safe_text(result), 3000, prefer_breaks=False)
            if result and (not parts or len(parts) > budget):
                parts = ["结果超过单次回复上限，请缩小查询范围。"]
            for part in parts:
                if command == "ai" and (
                    self.runtime is not runtime or not runtime.allowed(origin)
                ):
                    return
                if can_send and not can_send():
                    return
                if len(parts) == 1 and await send_rich(
                    event, command, part, getattr(runtime, "documents", None)
                ):
                    break
                reply = event.plain_result(part)
                if (
                    command != "ai"
                    or len(parts) > 1
                    or "\n参考资料" in part
                    or "\nSources" in part
                    or part.endswith(FORECAST_CREDIT)
                ):
                    reply = reply.use_markdown(False)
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
            runtime.health.last_command_error = time.time()
            logger.warning(f"滑稽插件命令失败：{type(exc).__name__}")
            message = "服务暂时不可用，过会儿再试。如果还是不行，把命令名和出错时间告诉管理员就好。"
            if (
                getattr(exc, "status_code", None) == 429
                or type(exc).__name__ == "RateLimitError"
            ):
                message = "请求太多，服务暂时限流了。请稍后再试。"
            await event.send(event.plain_result(message))
        finally:
            gate.leave(busy_key)

    async def dispatch(self, command, argument, event):
        async def reply_image(path, caption):
            return await event.send(
                event.make_result()
                .message(caption)
                .file_image(path)
                .use_markdown(False)
            )

        async def reply_text(text):
            await event.send(event.plain_result(text).use_markdown(False))

        if command in ("lookup_binding", "force_unbind"):
            targets = [
                str(part.qq)
                for part in event.get_messages()
                if isinstance(part, At) and str(part.qq) != str(event.get_self_id())
            ]
            if targets:
                argument = targets[0] if len(targets) == 1 else ""
        return await self.commands.dispatch(
            command,
            argument,
            event.unified_msg_origin,
            str(event.get_sender_id()),
            reply_image=reply_image,
            reply_text=reply_text,
            quote=_bot_quote(event) if command == "ai" else None,
        )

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
        async with self._lifecycle:
            runtime, self.runtime, self.commands = self.runtime, None, None
            try:
                if runtime:
                    await runtime.close()
            finally:
                await self.services.close()
