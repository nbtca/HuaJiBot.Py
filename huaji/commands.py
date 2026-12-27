"""Framework-independent command handling for already parsed QQ messages."""

from datetime import datetime, timedelta

from . import REVISION, VERSION
from .business import PORTAL_URL
from .codex_reset import latest_reset
from .services import TZ, WEEK_RANGE, detail_text, next_text, schedule_text
from .summaries import SummaryError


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
• /codexreset 或 /reset：查看 Tibo 最新的 Codex 额度重置公告

【管理与其他】
• 公告 <内容> (announce)：发布本群文本公告（仅管理员）
• 状态 (status)：查看插件运行状态
• 帮助 (help)：查看本帮助

直接发送命令即可，也支持 / 前缀。"""

MINECRAFT_HELP = """【Minecraft】
• /codexreset 或 /reset：查看 Tibo 最新的 Codex 额度重置公告
• 查询 (mc)：查看服务器在线玩家与状态
• 事件 (events)：查看游戏事件转发开关
• 事件 <加入|聊天|死亡|进度> <开|关>：开关游戏事件（仅管理员）
• 帮助 (help)：查看本帮助

直接发送命令即可，也支持 / 前缀。"""


class Commands:
    def __init__(self, runtime, generate):
        self.runtime = runtime
        self.services = runtime.services
        self.config = runtime.config
        self.generate = generate

    async def players(self, origin):
        result = await self.runtime.players(origin)
        return result if result is not None else await self.services.minecraft()

    def minecraft_rules(self, origin):
        return [
            r
            for c in self.config.get("minecraft_clients", [])
            for r in c.get("groups", [])
            if r.get("session") == origin
        ]

    def help_text(self, origin):
        return MINECRAFT_HELP if self.minecraft_rules(origin) else HELP

    async def dispatch(
        self, command, argument, origin, sender, *, reply_image=None, reply_text=None
    ):
        """Return reply text or None when silent or already delivered by a callback."""
        if not self.runtime.allowed(origin):
            return "该会话未授权。"
        if command == "reset":
            return "用法：/reset" if argument else await latest_reset(self.services)
        if command == "news":
            news = self.runtime.news
            if not news:
                return "AI 资讯未启用"
            return await news.command(argument, reply_image)
        if command == "help":
            return self.help_text(origin)
        if command == "status":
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
            index, _, rest = argument.partition(" ")
            if not index.removeprefix("-").isdecimal():
                return "请提供日程序号，例如：日程详情 2"
            weeks = parse_weeks(rest.strip())
            if isinstance(weeks, str):
                return weeks
            return await self.services.calendar(detail_text, int(index), weeks)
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
            days = {"": 1, "昨天": 1, "今天": 0, "前天": 2}
            if argument not in days:
                return "用法：总结 [今天|昨天|前天]"
            day = datetime.now(TZ).date() - timedelta(days=days[argument])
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
                else "用法：公告 内容（发送普通消息，不修改 QQ 群公告栏）"
            )
        if command == "ai":
            if not self.config.get("ai_enabled", True):
                return "AI 入口已关闭。"
            if not argument:
                return "用法：问 问题"
            if len(argument) > 2000:
                return "问题请限制在 2000 字以内。"
            answer = await self.generate(
                origin,
                argument,
                self.config.get("ai_system_prompt", "请用简洁中文回答。"),
            )
            return answer or "模型未返回文本。"
        return self.help_text(origin)

    def events(self, argument, origin, sender):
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
        rules = self.minecraft_rules(origin)
        if not rules:
            return f"未找到群 {origin.rsplit(':', 1)[-1]} 的配置"
        name, _, state = argument.partition(" ")
        if not name:
            settings = [self.runtime.disabled_events(rule) for rule in rules]
            lines = []
            for label, event in types.items():
                count = sum(event not in disabled for disabled in settings)
                status = "开启" if count else "关闭"
                if 0 < count < len(settings):
                    status = f"部分开启（{count}/{len(settings)}）"
                lines.append(f"    {label}：{status}")
            status = "\n".join(lines)
            return f"类型 可选：{', '.join(types)}\n当前状态：\n{status}"
        if name not in types:
            return f"类型 可选：{', '.join(types)}"
        enabled = toggles.get(state.strip().lower())
        if enabled is None:
            current = types[name] not in self.runtime.disabled_events(rules[0])
            return f"状态 可选：true、false\n当前{name}状态：{current}"
        if sender not in self.config.get("admin_ids", []):
            return "只有机器人管理员可以修改事件转发设置"
        self.runtime.minecraft.set_event(rules, types[name], enabled)
        return f"已 {'开启' if enabled else '关闭'} 事件 {name} 的转发"
