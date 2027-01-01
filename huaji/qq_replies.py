"""Render optional QQ Markdown without turning quoted material into actions."""

import json
import re
import secrets
from urllib.parse import quote

from .ai_port import UNVERIFIED_QUOTE
from .public_roles import NO_ACTIVITIES, quoted_subject
from .repair_access import PREFIX
from .weather import FORECAST_CREDIT

_SOURCE = re.compile(r"https://docs\.nbtca\.space/[\w/-]+")
_LOGIN = re.compile(r"https://[a-zA-Z0-9.:-]+/saturday/login\?request=[\w-]+")
_COMMAND = re.compile(r"<qqbot-cmd-input [^>\n]*>", re.I)


def safe_text(text):
    return re.sub(r"<(?=(?:qqbot-|@|#\d))", "＜", text, flags=re.I)


def _without_links(text):
    # QQ fetches Markdown images itself. Only the renderer may create a link.
    text = re.sub(r"<(?=(?:https?://|mailto:))", "＜", text, flags=re.I)
    return re.sub(r"\](?=\s*[(\[:])", "］", text)


def quote_body(text):
    return _COMMAND.sub("", text).strip()


def _input(command, label, *, reply=False):
    return (
        f'<qqbot-cmd-input text="{quote(command, safe="")}" '
        f'show="{quote(label, safe="")}" reference="{str(reply).lower()}" />'
    )


def _sections(text):
    text = re.sub(r"(?m)^【([^】\n]+)】$", r"## \1", text)
    return re.sub(r"(?m)^• ", "- ", text)


def _schedule(text):
    heading, _, listing = text.partition("\n")
    blocks, _, hint = listing.rpartition("\n\n")
    match = re.fullmatch(r"发送「日程详情 序号( -?\d{1,3})?」查看详细信息", hint)
    if not match or not re.fullmatch(r"(?:近|过去)\d{1,3}周的日程：", heading):
        return None
    rows = ["**" + heading[:-1] + "**\n点序号填入详情命令。"]
    for index, block in enumerate(blocks.split("\n\n"), 1):
        label = f"#{index}"
        if not block.startswith(label + " "):
            return None
        link = _input(f"/日程详情 {index}{match[1] or ''}", label)
        body = block.removeprefix(label).replace("\n    ", "\n")
        rows.append(link + _without_links(body))
    return "\n\n".join(rows)


def _weather(text):
    head, _, body = text.removesuffix("\n" + FORECAST_CREDIT).partition("\n")
    if not re.fullmatch(r"[\u3400-\u9fff]{2,8}天气（北京时间）", head):
        return None
    if not re.fullmatch(r"[\u3400-\u9fff0-9:°C ().，。～（）%\n-]+", body):
        return None
    body = body.replace("，单小时", "。\n单小时")
    return (
        f"**{head}**\n\n{body}\n\n"
        "[Open-Meteo](https://open-meteo.com/) · "
        "[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · 已整理成中文"
    )


def _help(text):
    heading, *groups = text.split("\n\n")
    if not heading.endswith("群助手】"):
        return _sections(text)
    rows = [f"**{heading[1:-1]}**", "点蓝字填入命令，确认后发送。"]
    for group in groups:
        title, *items = group.splitlines()
        links = []
        for item in items:
            label, _, cmd = item.partition("　")
            links.append(_input(cmd, label))
        rows.append(f"**{title}**\n" + "　".join(links))
    return "\n\n".join(rows)


def _markdown(command, text, documents=None):
    if command == "schedule":
        return _schedule(text)
    if command == "help" and text.startswith("【"):
        return _help(text)
    if command == "repair" and text.startswith(PREFIX):
        content = text.removeprefix(PREFIX)
        intro = "**" + PREFIX + "**\n\n"
        first, _, last = content.rpartition("\n")
        if _LOGIN.fullmatch(last):
            return intro + first + "\n\n[登录 NBTCA 账号](" + last + ")"
        if "未开启" in content and "/工单" in content:
            return intro + content + "\n\n" + _input("/工单", "查看工单")
        if "未开启" in content or "请求较多" in content or "无法确认" in content:
            return None
        actions = (
            [_input("/维修 绑定", "绑定账号")]
            if "/维修 绑定" in content or "已解绑" in content
            else [
                _input("/维修 队列", "看队列"),
                _input("/维修 ", "查单号"),
                _input("/维修 解绑", "解绑"),
            ]
        )
        return intro + content + "\n\n" + "　".join(actions)
    if command == "summary" and text.startswith("📊 "):
        head, _, body = text.partition("\n")
        return "## " + head + "\n\n" + _sections(_without_links(body))
    if command == "ai":
        if text == UNVERIFIED_QUOTE:
            return text + "\n\n" + _input("/问 ", "重新提问")
        if text.endswith("\n" + FORECAST_CREDIT):
            return _weather(text)
        english = "\nSources" in text and "\n参考资料" not in text
        body, sep, refs = text.rpartition("\nSources" if english else "\n参考资料")
        if not sep:
            return None
        lines = refs.splitlines()
        if (
            not lines
            or not 1 <= len(lines[1:]) <= 3
            or not all(_SOURCE.fullmatch(link) for link in lines[1:])
        ):
            return None
        links = []
        for i, link in enumerate(lines[1:], 1):
            title = documents.title_for(link) if documents else ""
            label = re.sub(r"[^\w\u3400-\u9fff .（）-]", "", title).strip()[:18]
            if not label:
                label = f"Source {i}" if english else f"原文 {i}"
            links.append(f"[{label}]({link})")
        sources = "\n".join(links)
        if lines[0]:
            sources = (
                "Using the last saved copy.\n"
                if english
                else "资料更新失败，沿用上次的版本。\n"
            ) + sources
        actions = []
        if not english and (subject := quoted_subject(body)):
            if subject.isascii() and "维护者名单" not in body:
                actions.append(_input(f"/问 {subject}维护了哪些文档", "维护的文档"))
            elif (
                not subject.isascii()
                and NO_ACTIVITIES not in body
                and len(body.splitlines()) == 1
                and lines[1].endswith("/about/organization")
            ):
                actions.append(_input(f"/问 {subject}做过什么", "做过什么"))
        actions.append(
            _input("/ai ", "Follow up", reply=True)
            if english
            else _input("/问 ", "追问", reply=True)
        )
        return "\n\n".join((_without_links(body), sources, "　".join(actions)))
    return None


_FORMAT_ERRORS = {
    304036: "无markdown模板权限",
    40034011: "无效的markdown内容",
    40034106: "消息不支持该指令类型",
    40034108: "指令参数长度超限",
    40034109: "指令参数解析失败",
    40034124: "markdown消息参数错误",
    40034127: "无markdown模板权限",
}


def _format_rejected(error):
    # botpy may expose the QQ response as JSON or just the message field.
    message = str(error).strip()
    if message.startswith("{"):
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return False
        code = data.get("code")
        return type(code) is int and code in _FORMAT_ERRORS
    message = "".join(message.lower().split())
    return message == "不允许发送原生markdown" or message in _FORMAT_ERRORS.values()


async def send_rich(event, command, text, documents=None):
    """Use one passive reply. Fall back only when QQ explicitly rejects the format."""
    raw = getattr(event.message_obj, "raw_message", None)
    group = getattr(raw, "group_openid", None)
    message_id = getattr(event.message_obj, "message_id", None)
    api = getattr(getattr(event, "bot", None), "api", None)
    if not group or not message_id or not api:
        return False
    body = _markdown(command, safe_text(text), documents)
    if not body or len(body) > 3000:
        return False
    try:
        receipt = await api.post_group_message(
            group_openid=group,
            msg_id=message_id,
            msg_seq=secrets.randbelow(10000) + 1,
            msg_type=2,
            markdown={"content": body},
        )
    except RuntimeError as error:
        if _format_rejected(error):
            return False
        raise
    if not isinstance(receipt, dict) or not receipt.get("id"):
        raise RuntimeError("Missing QQ Markdown receipt")
    return True
