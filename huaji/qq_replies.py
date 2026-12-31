"""Render optional QQ Markdown without turning quoted material into actions."""

import re
import secrets
from urllib.parse import quote

from .repair_access import PREFIX

_SOURCE = re.compile(r"https://docs\.nbtca\.space/[\w/-]+")
_LOGIN = re.compile(r"https://[a-zA-Z0-9.:-]+/saturday/login\?request=[\w-]+")
_COMMAND = re.compile(r"<qqbot-cmd-input [^>\n]*>", re.I)


def safe_text(text):
    return re.sub(r"<(?=(?:qqbot-|@|#\d))", "＜", text, flags=re.I)


def _without_links(text):
    # QQ fetches Markdown images itself. Only the renderer may create a link.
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
        rows.append("　".join([f"**{title}**", *links]))
    return "\n\n".join(rows)


def _markdown(command, text, documents=None):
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
        body, sep, refs = text.rpartition("\n参考资料")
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
            links.append(f"[{label or f'原文 {i}'}]({link})")
        sources = "　".join(links)
        if lines[0]:
            sources = "资料更新失败，沿用上次的版本。\n" + sources
        return (
            _without_links(body)
            + "\n\n"
            + sources
            + "　"
            + _input("/问 ", "追问", reply=True)
        )
    return None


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
        if "不允许发送原生 markdown" in str(error).lower():
            return False
        raise
    if not isinstance(receipt, dict) or not receipt.get("id"):
        raise RuntimeError("Missing QQ Markdown receipt")
    return True
