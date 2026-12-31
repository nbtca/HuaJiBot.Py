"""Look up public service records without identifying chat participants."""

import re


def _section(text: str, heading: str) -> str:
    match = re.search(rf"(?ms)^## {heading}[ \t]*\n(.*?)(?=^#|\Z)", text)
    return match[1] if match else ""


def _leadership(text: str, name: str):
    section = _section(text, "历届领导")
    table = re.match(
        r'\s*(?:<div class="nb-people-table">\s*)?(\| *届 *\|.*(?:\n\|.*)+)', section
    )
    if not table:
        return
    header, _, *rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in table[1].splitlines()
    ]
    for row in reversed(rows):
        term = row[0]
        if len(row) != len(header) or not re.fullmatch(
            r"\d{1,3}(?:[–-]\d{1,3})? *届后?", term
        ):
            continue
        for role, people in zip(header, row, strict=True):
            if name not in re.split(r"\s*、\s*", people):
                continue
            if role in {"会长", "副会长"} and not term.endswith("后"):
                yield f"据《组织与沿革》，{name}是计协 {term}{role}。"
            elif role in {"会长", "副会长", "开发", "维修", "宣传", "组织"}:
                yield f"《组织与沿革》中，{name}列在“{term}”的“{role}”栏。"


def _lectures(text: str, name: str):
    title = re.search(r"(?m)^# ([A-Z]+\d+)[ \t]*$", text)
    if not title:
        return
    section = _section(text, r"办过的[^\n]*")
    for date, speakers in re.findall(
        r"(?m)^(\d{4} *年 *\d{1,2} *月 *\d{1,2} *日)那场[在，].*?。主讲(?:人)?[是为]([^，。\n]+)",
        section,
    ):
        people = re.sub(r"[一二两三四五六七八九十\d]+位成员$", "", speakers)
        if name in re.split(r"\s*、\s*", people):
            role = "主讲人之一" if "、" in people else "主讲人"
            yield f"{date}的 {title[1]} 讲座中，{name}是{role}。"


def public_roles(files: list[dict], name: str) -> list[tuple[str, str]]:
    """Return at most three attributed facts for a complete name in public records."""
    if not re.fullmatch(r"[\u3400-\u9fff]{2,4}", name) or name in {
        "待补",
        "待定",
        "空缺",
        "待核实",
        "未知",
        "暂无",
    }:
        return []
    positions, lectures = [], []
    for page in files:
        path, text = page["path"], page["content"]
        if path != "about/organization.md" and not path.startswith("concepts/"):
            continue
        if name not in text:
            continue
        text = re.sub(r"<!--.*?-->|```.*?```", "", text, flags=re.S)
        if path == "about/organization.md":
            positions.extend((fact, path) for fact in _leadership(text, name))
        else:
            lectures.extend((fact, path) for fact in _lectures(text, name))
    return list(dict.fromkeys(positions + lectures))[:3]
