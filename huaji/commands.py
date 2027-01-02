"""Framework-independent command handling for already parsed QQ messages."""

import re
from datetime import datetime, timedelta

from . import REVISION, VERSION
from .ai_port import UNVERIFIED_QUOTE, request_notice, response_notice
from .business import PORTAL_URL
from .codex_reset import latest_reset
from .documents import answer_question
from .repair_access import PREFIX, contains_repair
from .routing import BINDINGS, EVENTS, SUMMARY_DAYS, parse_detail, parse_weeks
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

HELP = """【其他命令】
/codex：查看最近一次 Codex 额度重置公告。
/状态（/status）查看机器人运行状态。
/公告 内容（/announce）仅限机器人管理员。
/帮助 返回常用操作。"""

MINECRAFT_HELP = (
    """【Minecraft】
/查询（/mc）查看在线玩家和服务器状态。
/事件（/events）查看哪些游戏消息会转发到群里。
机器人管理员可用 /事件 聊天 关 停止转发聊天。也可以设置加入、死亡和进度，发送“开”恢复。

"""
    + HELP
)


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
            if not self.runtime.repairs.allowed(origin):
                return self.runtime.repairs.unavailable(origin)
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

    def help_text(self, origin, *, full=False):
        minecraft = bool(self.minecraft_rules(origin))
        menu = ["【Minecraft 群助手】" if minecraft else "【NBTCA 群助手】"]
        guide = []

        def section(title, actions, instructions):
            if actions:
                lines = [f"{label}　{cmd}" for label, cmd in actions]
                menu.append("\n".join([title, *lines]))
            if instructions:
                guide.append(f"【{title}】\n{instructions}")

        if minecraft:
            section("游戏", [("在线玩家", "/查询"), ("转发设置", "/事件")], "")
            if self.config.get("bridge_bindings", True):
                section(
                    "游戏显示名",
                    [
                        ("绑定", "/绑定 游戏ID"),
                        ("查看", "/我的绑定"),
                        ("解除", "/解绑"),
                    ],
                    (
                        "/绑定 游戏ID [服务器名]，上线后查收私聊，用 /验证 六位验证码 确认角色。\n"
                        if self.config.get("bridge_binding_verify", True)
                        else "/绑定 游戏ID（仅本群显示，未验证账号归属）\n"
                    )
                    + "/我的绑定、/解绑、/查绑定 @用户、/强制解绑 @用户（仅管理员）",
                )
        else:
            if self.config.get("ai_enabled", True):
                section(
                    "计协问答",
                    [
                        ("自由提问", "/问 "),
                        ("怎么加入", "/问 怎么加入计协？"),
                        ("宁波天气", "/问 今天宁波的天气怎么样？"),
                    ],
                    "/问 怎么加入计协？\n也可以用 /ai。想追问时，引用我的文字回复，再写新问题，比如 /问 要带什么？",
                )
                section(
                    "社务",
                    [
                        ("预约维修", "/问 怎么预约维修？"),
                        ("借教室", "/问 办讲座怎么借教室？"),
                        ("活动报销", "/问 活动经费怎么报销？"),
                    ],
                    "/问 怎么预约维修？\n/问 办讲座怎么借教室？\n/问 活动经费怎么报销？",
                )
            if self.config.get("calendar_enabled", True):
                section(
                    "活动",
                    [
                        ("未来一周", "/日程"),
                        ("下次活动", "/最近日程"),
                        ("日程详情", "/日程详情 1"),
                    ],
                    "/日程 2 查看未来两周，/日程 -1 查看过去一周。\n/最近日程 查看下次活动。\n/日程详情 1 查看第一项。数字可换成列表里的序号。\n英文命令为 /schedule、/next 和 /detail。",
                )
            if self.runtime.summary.consent(origin, self.runtime.allowed)():
                section(
                    "群聊",
                    [
                        ("今天总结", "/总结 今天"),
                        ("昨天总结", "/总结 昨天"),
                        ("前天总结", "/总结 前天"),
                    ],
                    "/总结 今天 只整理本群今天已记录的消息。可换成昨天或前天。/总结 和 /summary 默认查昨天。",
                )
        if self.runtime.repairs.tickets_allowed(origin):
            repairs = [("查看工单", "/工单"), ("文字工单", "/工单 文字")]
            usage = (
                "/工单（/tickets）查看进行中的维修工单。用 /工单 文字 查看文字列表。"
            )
            if self.runtime.repairs.allowed(origin):
                repairs.append(("个人查询", "/维修"))
                usage += "\n/维修 绑定 登录本人的 NBTCA 账号。确认后用 /维修 队列 或 /维修 42 查询，发 /维修 解绑 退出。"
            section("维修", repairs, usage)
        news = (
            [("看早报", "/早报"), ("文字早报", "/早报 文字")]
            if not minecraft and self.runtime.news
            else []
        )
        section(
            "资讯",
            news + [("Codex 额度", "/codex")],
            "/早报 查看最近一期橘鸦 AI 早报。用 /早报 文字 阅读文字版。"
            if news
            else "",
        )
        section("更多", [("全部用法", "/帮助 全部"), ("运行状态", "/状态")], "")
        if full:
            return "\n\n".join([*guide, MINECRAFT_HELP if minecraft else HELP])
        return "\n\n".join(menu)

    async def binding(self, command, argument, origin, sender):
        if not self.config.get("bridge_bindings", True) or not self.minecraft_rules(
            origin
        ):
            return "本群未启用游戏 ID 绑定。"
        store = self.runtime.store
        if command == "bind":
            return await self.runtime.bindings.request(origin, sender, argument)
        if command == "verify_binding":
            return await self.runtime.bindings.verify(origin, sender, argument)
        target = sender
        if command in ("lookup_binding", "force_unbind"):
            if command == "force_unbind" and sender not in self.config.get(
                "admin_ids", []
            ):
                return "只有机器人管理员可以强制解绑。"
            if not re.fullmatch(r"[A-Za-z0-9_-]+", argument):
                return "请 @一位群成员或提供其 UID。"
            target = argument
        elif argument:
            return "用法：/解绑" if command == "unbind" else "用法：/我的绑定"
        if command in ("unbind", "force_unbind"):
            cancelled = self.runtime.bindings.cancel(origin, target)
            if store.unbind_game_id(origin, target) or cancelled:
                return "已解除本群游戏 ID 绑定。"
        elif name := store.game_id(origin, target):
            if self.config.get("bridge_binding_verify", True) and not store.game_id(
                origin, target, verified=True
            ):
                return f"待验证：{name}，请本人上线后发送 /绑定 {name}。"
            return f"本群已绑定的游戏 ID：{name}"
        return "尚未在本群绑定游戏 ID。"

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
        if command in BINDINGS.values():
            return await self.binding(command, argument, origin, sender)
        if command == "reset":
            return "用法：/codex" if argument else await latest_reset(self.services)
        if command == "news":
            news = self.runtime.news
            if not news:
                return "AI 资讯未启用"
            return await news.command(argument, reply_image)
        if command == "help":
            if argument not in ("", "全部"):
                return "用法：/帮助 查看常用操作，/帮助 全部 查看命令示例。"
            return self.help_text(origin, full=bool(argument))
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
            if argument not in ("", "文字"):
                return "用法：/工单 查看图卡，/工单 文字 查看文字列表。"

            async def reply_card(path):
                return await reply_image(path, f"去处理：{PORTAL_URL}")

            return await self.runtime.ticket_reply(
                origin, reply_card if reply_image and not argument else None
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
                return "本群的问答功能已关闭。"
            if not argument:
                return "在 /问 后面写上问题，比如 /问 怎么加入计协？"
            if len(argument) > 2000:
                return "问题超过了 2000 字，分几次问吧。"
            if notice := request_notice(argument):
                return notice
            result = await self._lookup(origin, argument)
            if result is not None:
                return result if self.runtime.allowed(origin) else None
            if quote == "":
                return UNVERIFIED_QUOTE
            if quote and (notice := response_notice(quote) or request_notice(quote)):
                return notice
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
            if not answer:
                return "这次没能答上来。过会儿再试试。"
            return response_notice(answer) or answer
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
