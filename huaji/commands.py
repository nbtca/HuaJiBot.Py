"""Framework-independent command handling for already parsed QQ messages."""

import re
from datetime import datetime, timedelta

from . import REVISION, VERSION
from .business import PORTAL_URL
from .codex_reset import latest_reset
from .documents import answer_question
from .repair_access import PREFIX, contains_repair
from .routing import EVENTS, SUMMARY_DAYS, parse_detail, parse_weeks
from .services import TZ, daily_schedule, detail_text, next_text, schedule_text
from .summaries import SummaryError
from .weather import weather_answer

_DAY = {"昨天": -1, "今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2}
_SCHEDULE = re.compile(
    r"(?:社团|协会|nbtca)?(昨天|今天|今日|明天|明日|后天)?(?:社团|协会|nbtca)?"
    r"(?:的)?(?:有哪些|有什么|有没有)?(?:日程|活动|安排)(?:安排)?"
    r"(?:有哪些|是什么|有什么|吗|在哪里|在什么地方|几点开始)?"
    r"(?:[？?，,](?:请)?(?:给出|附上|告诉我|列出)?(?:具体的?)?(?:时间|地点|时间和地点))?"
)

HELP = """【日常查询】
• 日程 [周数]（/schedule）：查看社团日程，默认未来 1 周，负数查过去
• 最近日程（/next）：查看最近一次日程详细信息
• 日程详情 <序号> [周数]（/detail）：查看日程列表中指定序号的详细信息
• 工单（/tickets）：查看进行中的维修工单
• 总结 [今天|昨天|前天]（/summary）：生成群聊总结，默认昨天
• /问 <问题> 或 /ai <问题>：向 AI 提问
• 早报：查看橘鸦 AI 早报
• /codex：查看 Tibo 最新的 Codex 额度重置公告

【管理与其他】
• /公告 <内容>（/announce）：发布本群文本公告（仅管理员）
• 状态（/status）：查看插件运行状态
• 帮助（/help）：查看本帮助

中文查询可直接发送。英文命令、提问和管理操作请加 /。"""

MINECRAFT_HELP = """【Minecraft】
• /codex：查看 Tibo 最新的 Codex 额度重置公告
• 查询（/mc）：查看服务器在线玩家与状态
• 事件（/events）：查看游戏事件转发开关
• /事件 <加入|聊天|死亡|进度> <开|关>：开关游戏事件（仅管理员）
• 帮助（/help）：查看本帮助

中文查询可直接发送。英文命令、提问和管理操作请加 /。"""


class Commands:
    def __init__(self, runtime, generate):
        self.runtime = runtime
        self.services = runtime.services
        self.config = runtime.config
        self.generate = generate

    async def players(self, origin):
        result = await self.runtime.players(origin)
        return result if result is not None else await self.services.minecraft()

    async def _lookup(self, origin, question):
        if contains_repair(question):
            return "请单独发送 /维修 命令。不要把登录链接或确认命令发给 AI。"
        text = "".join(question.lower().split()).rstrip("。？?!！")
        text = re.sub(
            r"^(?:请问[，,]?|请|帮我)?(?:查一下|查查|查询|看看|列出)?", "", text
        )
        if match := _SCHEDULE.fullmatch(text):
            if day := match[1]:
                return await self.services.calendar(daily_schedule, _DAY[day])
            return await self.services.calendar(schedule_text, 1)
        if re.fullmatch(
            r"(?:最近|下一次)(?:的)?(?:社团)?(?:日程|活动)(?:是什么|在什么时候)?", text
        ):
            return await self.services.calendar(next_text)
        if re.fullmatch(
            r"(?:现在|目前|当前)?(?:有哪些|有什么|进行中的)?(?:维修)?工单(?:列表|有哪些|情况)?",
            text,
        ):
            return await self.runtime.ticket_reply(origin) or "本群未开启工单查询。"
        if re.search(
            r"(?:工单|报修|维修单)(?:号|编号)?[：:#]?[0-9]+|[0-9]+号(?:维修)?工单",
            text,
        ):
            return "请用 /维修 加上工单号查询实时进度，例如 /维修 42。"
        if re.fullmatch(
            r"(?:mc|我的世界|游戏)?(?:服务器)?(?:现在|目前)?(?:有谁在线|有几个人在线|有哪些玩家在线|在线玩家|谁在线)",
            text,
        ):
            return await self.players(origin)
        if text in ("早报", "今天的早报", "ai早报", "今天的ai早报"):
            news = self.runtime.news
            return await news.command("") if news else "AI 资讯未启用"
        if text in ("codex额度重置", "codex额度重置公告", "codex最新重置公告"):
            return await latest_reset(self.services)
        return await weather_answer(self.services, question, datetime.now(TZ))

    def minecraft_rules(self, origin):
        return [
            r
            for c in self.config.get("minecraft_clients", [])
            for r in c.get("groups", [])
            if r.get("session") == origin and r.get("enabled", True)
        ]

    def help_text(self, origin):
        text = MINECRAFT_HELP if self.minecraft_rules(origin) else HELP
        repairs = getattr(self.runtime, "repairs", None)
        if repairs and repairs.allowed(origin):
            text += "\n• /维修 绑定：登录本人账号后查询队列或工单状态"
        return text

    async def dispatch(
        self,
        command,
        argument,
        origin,
        sender,
        *,
        reply_image=None,
        reply_text=None,
        quote=None,
    ):
        """Return reply text or None when silent or already delivered by a callback."""
        if not self.runtime.allowed(origin):
            return "该会话未授权。"
        if command == "repair":
            answer = await self.runtime.repairs.command(origin, sender, argument)
            return PREFIX + answer if answer else None
        if command == "reset":
            return "用法：/codex" if argument else await latest_reset(self.services)
        if command == "news":
            news = self.runtime.news
            if not news:
                return "AI 资讯未启用"
            return await news.command(argument, reply_image)
        if command == "help":
            return "用法：/帮助" if argument else self.help_text(origin)
        if command == "status":
            if argument:
                return "用法：/状态"
            return (
                f"滑稽插件 v{VERSION} · {REVISION[:10]}\n命令关键词触发；随机回复关闭\n"
                f"通知队列：{self.runtime.store.counts()}"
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
            detail = parse_detail(argument)
            if isinstance(detail, str):
                return detail
            return await self.services.calendar(detail_text, *detail)
        if command == "tickets":
            if argument:
                return "用法：工单"

            async def reply_card(path):
                return await reply_image(path, f"去处理：{PORTAL_URL}")

            return await self.runtime.ticket_reply(
                origin, reply_card if reply_image else None
            )
        if command == "mc":
            if argument:
                return "用法：查询"
            return await self.players(origin)
        if command == "events":
            return self.events(argument, origin, sender)
        if command == "summary":
            cfg = self.config["summary"]
            summary = self.runtime.summary
            authorized = summary.consent(origin, self.runtime.allowed)
            if not authorized():
                return None
            if argument not in SUMMARY_DAYS:
                return "用法：总结 [今天|昨天|前天]"
            day = datetime.now(TZ).date() - timedelta(days=SUMMARY_DAYS[argument])
            if reply_text:
                await reply_text(f"收到，正在总结 {day} 的聊天记录…")
                if not authorized():
                    return None
            try:
                result = await summary.generate(origin, day, authorized=authorized)
            except TimeoutError:
                result = f"总结超时（{cfg['timeout_seconds']}s），请稍后再试"
            except SummaryError as exc:
                result = f"总结失败：{exc}"
            except Exception:
                # The outer command handler would otherwise send an error reply.
                if not authorized():
                    return None
                raise
            if not authorized():
                return None
            return result or "该日消息数量不足，未生成总结"
        if command == "announce":
            if sender not in self.config.get("admin_ids", []):
                return "只有配置的机器人管理员可以发布公告。"
            return (
                "【群公告】\n" + argument[:1500]
                if argument
                else "用法：/公告 内容（发送普通消息，不修改 QQ 群公告栏）"
            )
        if command == "ai":
            if not self.config.get("ai_enabled", True):
                return "AI 入口已关闭。"
            if not argument:
                return "用法：/问 问题"
            if len(argument) > 2000:
                return "问题请限制在 2000 字以内。"
            result = await self._lookup(origin, argument)
            if result is not None:
                return result if self.runtime.allowed(origin) else None
            if quote == "":
                return "无法确认引用的是机器人回复，或引用内容无法读取。请用 /问 重新写出完整问题。"
            answer = await answer_question(
                self.runtime,
                self.generate,
                origin,
                argument,
                self.config.get("ai_system_prompt", "请用简洁中文回答。"),
                **({"quote": quote} if quote else {}),
            )
            if not self.runtime.allowed(origin):
                return None
            return answer or "模型未返回文本。"
        return self.help_text(origin)

    def events(self, argument, origin, sender):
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
        rules = self.minecraft_rules(origin)
        if not rules:
            return f"未找到群 {origin.rsplit(':', 1)[-1]} 的配置"
        if not argument:
            settings = [self.runtime.disabled_events(rule) for rule in rules]
            lines = []
            for label, event in EVENTS.items():
                count = sum(event not in disabled for disabled in settings)
                status = "开启" if count else "关闭"
                if 0 < count < len(settings):
                    status = f"部分开启（{count}/{len(settings)}）"
                lines.append(f"    {label}：{status}")
            status = "\n".join(lines)
            return f"类型 可选：{', '.join(EVENTS)}\n当前状态：\n{status}"
        parts = argument.split(maxsplit=1)
        name = parts[0]
        if name not in EVENTS:
            return f"类型 可选：{', '.join(EVENTS)}"
        enabled = toggles.get(parts[1].lower()) if len(parts) > 1 else None
        if enabled is None:
            current = EVENTS[name] not in self.runtime.disabled_events(rules[0])
            return f"状态 可选：true、false\n当前{name}状态：{current}"
        if sender not in self.config.get("admin_ids", []):
            return "只有机器人管理员可以修改事件转发设置"
        self.runtime.minecraft.set_event(rules, EVENTS[name], enabled)
        return f"已 {'开启' if enabled else '关闭'} 事件 {name} 的转发"
