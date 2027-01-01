"""Look up public service records without identifying chat participants."""

import re
import unicodedata
from datetime import date

_ORGANIZATION = "about/organization.md"
_MISSING = {"待补", "待定", "空缺", "待核实", "未知", "暂无", "暂缺", "未定"}
_ROLE = r"副?会长|(?:开发|维修|宣传|组织)(?:部部长|部长|队长|[部队]?的?负责人)"
_NUMBER = (
    r"(?:\d{1,3}|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])"
)
_ORDINAL = rf"第?{_NUMBER}(?:[–至-]{_NUMBER})?届后?"
_TERM = rf"{_ORDINAL}|现任|本届|这(?:一)?届|当前|现在|上任|上(?:一)?届|历届|\d{{4}}年|\d{{2,4}}级"
_NAME = r"[\u3400-\u9fff]{2,4}?"
_TABLE_TERM = r"\d{1,3}(?:[–-]\d{1,3})? *届后?"
_LOGIN = r"[A-Za-z0-9-]{1,39}"
_DAY = r"\d{4} *年 *\d{1,2} *月 *\d{1,2} *日"
_UNCONFIRMED = re.compile(
    r"待定|待核实|待确认|拟定|原定|延期|取消|撤销|未举办|未举行|未开讲|postponed|cancelled|canceled",
    re.I,
)
NO_ACTIVITIES = "我没查到这个名字参与具体活动的记录。"
_RECORD_LINE = re.compile(
    r"(?:据《组织与沿革》，|《组织与沿革》把 \d+ 届（\d+ 年）列为本届。)"
    rf"(?:({_NAME})是(?:计协 )?{_TABLE_TERM}副?会长(?:之一)?|{_TABLE_TERM}副?会长是({_NAME})"
    rf"|{_TABLE_TERM}的“\w+”栏列的是({_NAME}))。"
    rf"|《组织与沿革》中，({_NAME})列在“{_TABLE_TERM}”的“\w+”栏。"
    rf"|{_DAY}的 [A-Z]+\d+ 讲座中，({_NAME})是主讲人(?:之一)?。"
    rf"|{_DAY}，({_NAME})牵头举办了 [A-Z]+\d+ 讲座。"
    rf"|{_DAY}，({_LOGIN}) 在 NWDC 分享了《[^》]+》。"
    rf"|({_LOGIN}) 是 [^。]+ 的(?:主要维护者|贡献者)。"
    rf"|《[^》]+》的维护者名单里有 ({_LOGIN})。"
    rf"|({_LOGIN}) presented “[^”]+” at NWDC on [\d-]+\."
    rf"|.+ lists ({_LOGIN}) as (?:its main maintainer|a contributor|a maintainer)\."
)


def quoted_subject(quote: str) -> str | None:
    """Read a single subject from a verified record reply. An empty string means ambiguity."""
    if not quote:
        return None
    body = re.split(
        r"\n(?:参考资料|Sources)|\n\n(?=\[|资料更新失败|Using the last saved copy)|(?<=。)\s+组织与沿革\s+追问$",
        quote.strip(),
        maxsplit=1,
    )[0].removesuffix("\n" + NO_ACTIVITIES)
    subjects = set()
    for line in body.splitlines():
        if not line.strip():
            continue
        match = _RECORD_LINE.fullmatch(line.strip())
        if not match:
            if subjects or line.startswith(("据《组织与沿革》", "《组织与沿革》")):
                return ""
            return None
        subjects.add(match[match.lastindex])
    return subjects.pop() if len(subjects) == 1 else ""


def record_focus(text: str) -> str:
    if re.search(r"(?:讲|分享)[了过]|\bpresent\b", text, re.I):
        return "talks"
    if re.search(r"哪些文档|\bmaintain\b", text, re.I):
        return "guides"
    if "哪些项目" in text:
        return "projects"
    if re.search(
        r"做[了过]|贡献|哪些活动|负责什么|\b(?:do|done|contributed?)\b", text, re.I
    ):
        return "activities"
    return ""


def _is_name(value):
    return bool(re.fullmatch(_NAME, value)) and value not in _MISSING


def _visible(text):
    return re.sub(r"<!--.*?-->|```.*?```|~~~.*?~~~", "", text, flags=re.S)


def _section(text: str, heading: str) -> str:
    match = re.search(rf"(?ms)^## {heading}[ \t]*\n(.*?)(?=^#|\Z)", text)
    return match[1] if match else ""


def _offices(text):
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
        if len(row) != len(header) or not re.fullmatch(_TABLE_TERM, term):
            continue
        for role, people in zip(header, row, strict=True):
            if role in {"会长", "副会长", "开发", "维修", "宣传", "组织"}:
                yield term, role, re.split(r"\s*、\s*", people)


def _record(term, role, name):
    if role in {"会长", "副会长"} and not term.endswith("后"):
        return f"据《组织与沿革》，{name}是计协 {term}{role}。"
    return f"《组织与沿革》中，{name}列在“{term}”的“{role}”栏。"


def _office_query(text):
    question = re.sub(
        r"[\s\u200b-\u200f\ufeff]", "", unicodedata.normalize("NFKC", text)
    )
    question = re.sub(r"^(?:请问(?:一下)?|请教一下|你知道|有人知道),?", "", question)
    question = re.sub(r"(?:计算机协会|计协|协会|NBTCA)的?", "", question, flags=re.I)
    question = question.rstrip("?。!啊呢呀")
    if re.fullmatch(r"(?:现在|当前|本届|这(?:一)?届)?[是到]?第几届了?", question):
        return "本届", None, None
    if match := re.fullmatch(
        rf"(?:谁是)?({_TERM})?的?(?:是谁担任的?)?({_ROLE})"
        rf"(?:都?(?:是?谁|有谁|有哪些)|是哪位|是(?:第几|哪一?)届|叫什么(?:名字)?|是(?:不是)?({_NAME})吗)?",
        question,
    ):
        return match[1] or "本届", match[2], match[3]
    if match := re.fullmatch(
        rf"({_NAME})(?:同学)?(?:是|当过|担任过)(?:第几|哪一?|哪几)届的?({_ROLE})?",
        question,
    ):
        return None, match[2], match[1]
    if match := re.fullmatch(
        rf"({_NAME})(?:同学)?(现在是|是不是|是|当过|担任过)({_TERM})?的?({_ROLE})吗?",
        question,
    ):
        return (
            match[3] or ("本届" if match[2].endswith("是") else None),
            match[4],
            match[1],
        )
    return None


def is_office_question(text: str) -> bool:
    """Recognize public office questions without loading the document bundle."""
    return _office_query(text) is not None


def _number(match):
    digits = match[0].translate(str.maketrans("一二三四五六七八九", "123456789"))
    if "十" not in digits:
        return digits
    tens, ones = digits.split("十")
    return (tens or "1") + (ones or "0")


def _matches_term(label, requested):
    label = label.replace(" ", "").replace("-", "–")
    if label == requested:
        return True
    span = re.fullmatch(r"(\d+)–(\d+)届", label)
    return bool(
        span
        and re.fullmatch(r"\d+届", requested)
        and int(span[1]) <= int(requested[:-1]) <= int(span[2])
    )


def _current_term(source):
    anchors = set(
        re.findall(
            r"(?m)^本届[（(]第?(\d{1,3})届[,，](\d{4})年?[）)]",
            re.sub(r"[ \t]+", "", _section(source, "本届组织")),
        )
    )
    return anchors.pop() if len(anchors) == 1 else None


def _office_holders(prefix, label, role, people, name):
    field = f"{label}的“{role}”栏"
    if not all(_is_name(person) for person in people):
        if people == ["待补"]:
            return f"{prefix}{field}标着“待补”，暂时无法确认人选。"
        if any(re.fullmatch(r"[\w.-]+", value, re.ASCII) for value in people):
            return f"{prefix}{field}列的是账号，无法据此确认姓名。"
        return f"{prefix}{field}没有明确的姓名记录。"
    if name and name not in people:
        return f"{prefix}{field}没有列出这个名字。"
    names = name or "、".join(people)
    if role in {"会长", "副会长"} and re.fullmatch(r"\d+ *届", label):
        if name and len(people) > 1:
            return f"{prefix}{name}是 {label}{role}之一。"
        return f"{prefix}{label}{role}是{names}。"
    return f"{prefix}{field}列的是{names}。"


def office_answer(files: list[dict], text: str) -> str | None:
    """Answer only from the published leadership table and its explicit term label."""
    query = _office_query(text)
    if not query:
        return None
    term, role, name = query
    if role and role not in {"会长", "副会长"}:
        role = role[:2]
    source = next(
        (page["content"] for page in files if page["path"] == _ORGANIZATION), ""
    )
    source = _visible(source)
    rows = [
        (label, key, people)
        for label, key, people in _offices(source)
        if not role or role == key
    ]
    if not term:
        entries = [(label, key) for label, key, people in rows if name in people]
        if not _is_name(name) or not entries:
            return "我没在《组织与沿革》的历届领导表里查到相符的任职记录。"
        if len(entries) == 1:
            return _record(*entries[0], name)
        fields = "、".join(f"{label}的“{key}”栏" for label, key in entries)
        return f"《组织与沿革》在 {fields}列出了{name}。仅凭同名无法确认是同一人。"
    if term == "历届" or term.endswith("级"):
        return "你想查协会的第几届？届次和入学年级可能不同。"
    prefix = "据《组织与沿革》，"
    if not re.fullmatch(_ORDINAL, term):
        anchor = _current_term(source)
        if not anchor:
            return "《组织与沿革》没有明确标出本届，无法确认。请告诉我要查第几届。"
        current, year = anchor
        if term.endswith("年") and term != year + "年":
            return "我没查到这一年对应的协会届次。你想查第几届？"
        prefix = f"《组织与沿革》把 {current} 届（{year} 年）列为本届。"
        if not role:
            return prefix
        term = f"{int(current) - 1}届" if term.startswith("上") else current + "届"
    requested = (
        re.sub(_NUMBER, _number, term.removeprefix("第"))
        .replace("至", "–")
        .replace("-", "–")
    )
    matches = [
        (label, people) for label, _, people in rows if _matches_term(label, requested)
    ]
    if len(matches) != 1:
        return "我没在《组织与沿革》里查到明确记录，无法确认这届的人选。"
    label, people = matches[0]
    return _office_holders(prefix, label, role, people, name)


def _lectures(text: str, name: str):
    title = re.search(r"(?m)^# ([A-Z]+\d+)[ \t]*$", text)
    if not title:
        return
    for line in _section(text, r"办过的[^\n]*").splitlines():
        day = re.match(_DAY, line)
        if not day or _UNCONFIRMED.search(line):
            continue
        try:
            when = date(*map(int, re.findall(r"\d+", day[0])))
        except ValueError:
            continue
        if when > date.today():
            continue
        event = line[day.end() :]
        if match := re.match(r"那场[在，].*?。主讲(?:人)?[是为]([^，。]+)", event):
            people = re.sub(r"[一二两三四五六七八九十\d]+位成员$", "", match[1])
        elif match := re.match(
            rf"晚，会长({_NAME})牵头，请回[^。]+：({_NAME}、{_NAME}、{_NAME})。三人各讲一段",
            event,
        ):
            if name == match[1]:
                yield f"{day[0]}，{name}牵头举办了 {title[1]} 讲座。"
                continue
            people = match[2]
        else:
            continue
        if name in re.split(r"\s*、\s*", people):
            role = "主讲人之一" if "、" in people else "主讲人"
            yield f"{day[0]}的 {title[1]} 讲座中，{name}是{role}。"


def public_roles(files: list[dict], name: str, *, focus="") -> list[tuple[str, str]]:
    """Return at most three attributed facts for a complete name in public records."""
    if not _is_name(name):
        return []
    positions, lectures = [], []
    for page in files:
        path, text = page["path"], page["content"]
        if path != _ORGANIZATION and not path.startswith("concepts/"):
            continue
        if name not in text:
            continue
        text = _visible(text)
        if path == _ORGANIZATION:
            positions.extend(
                (_record(term, role, name), path)
                for term, role, people in _offices(text)
                if name in people
            )
        else:
            lectures.extend((fact, path) for fact in _lectures(text, name))
    if focus == "talks":
        return [(fact, path) for fact, path in lectures if "主讲" in fact][:3]
    if focus in {"projects", "guides"}:
        return []
    return list(dict.fromkeys(lectures + positions if focus else positions + lectures))[
        :3
    ]


def _credit(people, login):
    for item in re.split(r"、| 和 ", people):
        match = re.fullmatch(
            r"\[@?([a-z0-9-]+)\]\(https://github\.com/\1/?\)",
            item.strip(),
            re.I | re.ASCII,
        )
        if match and match[1].lower() == login:
            return match[1]
    return None


def public_title(text: str) -> str | None:
    """Return a short, publishable title for a credit or a source link."""
    text = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", text)
    if _UNCONFIRMED.search(text):
        return None
    if re.fullmatch(r"[\w .#+/·（）、，()—-]{1,80}", text) and not re.search(
        r"\d{7}|https?|手机|电话|联系|微信号|QQ号|真名|姓名|学号|住址|宿舍号|身份证",
        text,
        re.I,
    ):
        return text
    return None


def _talks(text, login, english):
    table = _section(text, "历次分享").strip().splitlines()
    if not table or re.sub(r"\s", "", table[0]) != "|日期|分享人|主题|":
        return
    for row in table[2:]:
        if not row.startswith("|"):
            break
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if len(cells) != 3:
            continue
        day, speakers, topic = cells
        speaker = _credit(speakers, login)
        subject = public_title(topic)
        if not speaker or not subject:
            continue
        try:
            when = date.fromisoformat(day)
        except ValueError:
            continue
        if when > date.today():
            continue
        if english:
            yield f"{speaker} presented “{subject}” at NWDC on {when}."
        else:
            yield f"{when.year} 年 {when.month} 月 {when.day} 日，{speaker} 在 NWDC 分享了《{subject}》。"


def contributions(files, login, *, english=False, focus=""):
    """Read published credits by exact account without joining them to personal records."""
    login = login.lower()
    talks, projects, guides = [], [], []
    for page in files:
        path = page["path"]
        if path.startswith("archived/") or login not in page["content"].lower():
            continue
        text = _visible(page["content"])
        if path == "concepts/nwdc.md":
            talks.extend((fact, path) for fact in _talks(text, login, english))
        heading = re.search(r"(?m)^# (.+)$", text)
        if not heading or not (title := public_title(heading[1].strip())):
            continue
        if path.startswith("concepts/"):
            for primary, others in re.findall(
                r"(?m)^主要维护者是 ([^，。\n]+)(?:，(?:其他长期)?贡献者还?有 ([^。\n]+))?。",
                text,
            ):
                if account := _credit(primary, login):
                    fact = (
                        f"{title} lists {account} as its main maintainer."
                        if english
                        else f"{account} 是 {title} 的主要维护者。"
                    )
                elif account := _credit(others, login):
                    fact = (
                        f"{title} lists {account} as a contributor."
                        if english
                        else f"{account} 是 {title} 的贡献者。"
                    )
                else:
                    continue
                projects.append((fact, path))
        header, sep, _ = text.partition("\n---\n")
        if not sep or not header.startswith("---\n"):
            continue
        entries = re.search(r"(?m)^maintainers:\n((?:  [^\n]+(?:\n|$))+)", header)
        if entries:
            for account in re.findall(r"(?m)^  - user: ([a-zA-Z0-9-]+)$", entries[1]):
                if account.lower() == login:
                    fact = (
                        f"“{title}” lists {account} as a maintainer."
                        if english
                        else f"《{title}》的维护者名单里有 {account}。"
                    )
                    guides.append((fact, path))
    if focus == "talks":
        return talks[-2:]
    if focus == "projects":
        return projects[:2]
    if focus == "guides":
        return guides[:2]
    return list(dict.fromkeys(talks[-1:] + projects + guides))[:2]
