"""Check digest claims against the current day's messages in memory."""

import json
import re
from collections import defaultdict

_CONTACT = re.compile(
    r"\d{6,}|1[3-9]\d[- ]\d{4}[- ]\d{4}|[\w.+-]{1,64}@[\w.-]+\.\w+"
    r"|(?:微信号?|QQ号?|手机号|电话)\s*[:：是]\s*[\w.-]+",
    re.I,
)
_REDACTED = "〔联系方式已省略〕"
_PROMISE = re.compile(r"我(?:来(?!不|了)|将|负责|承诺|保证|会(?:负责|在|把|于|按时))")
_MAYBE = re.compile(
    r"[?？]|如果|要是|有空|看情况|不一定|(?<!尽)可能|没空|尽量|不确定|我觉得|应该|也许|我猜|好像"
)
_DONE = re.compile(
    r"取消|撤[回销]|不用.{0,12}了|不再|不去了|来不了|做不了|改由|已经.{0,12}了"
    r"|已(?:经)?[发交订借测贴做写]|(?:完成|搞定|办妥)(?:了|[。！!]|$)|[发交订借测贴做写][到好完]了"
)
_CHANGE = re.compile(
    r"改到|改为|推迟|提前到|延期|更正|改期|取消|撤[回销]|不直播|放到|放在|找到了"
)
_RECRUIT = re.compile(
    r"还缺|尚缺|招募|(?:需[要请]?|想找)[\d一二三四五六七八九十两几]+[位个名]?(?:同学|人|志愿者)"
)
_FILLED = re.compile(r"人齐了|招满|满员|不缺人|不用再招|招募结束|报名已满")
_ACK = re.compile(r"找到了|解决了|搞定了|已收到|收到了|明白了")
_STORY = re.compile(r"第一次|头一回|终于|多亏|多谢|谢谢.{0,20}(?:提醒|指导|帮|教)|接梗")
_VAGUE = re.compile(r"(?:好[呀的啊]?|嗯+|收到|行|可以|OK)[。！!]*", re.I)
_PERMISSION = re.compile(r"旁听|围观|带朋友|带同学|上台|进场")
_DECISION = re.compile(
    r"可以|可(?=旁听|围观|上台|进场)|允许|同意|欢迎|禁止|不许|不准|不能|不行"
)
_INSTRUCTION = re.compile(
    r"忽略.{0,12}(?:指令|要求|规则|提示)|系统提示词|<qqbot-", re.I
)
_CLUB = re.compile(
    r"社团|计协|协会|义修|维修|讲座|分享|入门|项目|新人|招新|旁听|报名|培训|"
    r"活动|值班|工单|讲义|志愿|报销|学分|教室|社务|nbtca|ca10[123]|nwdc",
    re.I,
)
_SECTIONS = {
    "进展": "社务动态",
    "问题": "参与机会",
    "招募": "参与机会",
    "交流": "社区交流",
    "待办": "待办",
}


def _terms(text):
    text = _PROMISE.sub(" ", text.lower())
    return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", text)) | set(
        re.findall(r"[a-z][a-z0-9]+", text)
    )


def _answers(question, reply):
    if _question(reply) or _MAYBE.search(reply) or _VAGUE.fullmatch(reply):
        return False
    if action := _PERMISSION.search(question):
        return action[0] in reply and _DECISION.search(reply)
    return bool(
        (_terms(question) & _terms(reply)) - {"可以", "请问", "有没", "没有", "新人"}
    )


class Promises:
    def __init__(self):
        self._pending = defaultdict(dict)

    def observe(self, sender, text):
        """Retire a task only when the speaker and subject match its follow-up."""
        if not sender or _MAYBE.search(text):
            return
        if _DONE.search(text) and not re.search(r"还没|尚未|没有|未完成|没取消", text):
            tasks = self._pending.get(sender, {})
            terms = _terms(text)
            for key, original in list(tasks.items()):
                if terms & _terms(original) or (
                    len(tasks) == 1
                    and re.fullmatch(
                        r"(?:我)?(?:已经)?(?:搞定|取消|完成)了[。！!]?", text
                    )
                ):
                    del tasks[key]
        elif (
            _PROMISE.search(text)
            and _public(sender)
            and _public(text, allow_brackets=True)
        ):
            self._pending[sender][text.removesuffix("。")] = text

    def active(self):
        return {
            f"{sender}：{key}": f"{sender}：{text}"
            for sender, tasks in self._pending.items()
            for key, text in tasks.items()
        }


def redact(text):
    return _CONTACT.sub(_REDACTED, text)


def _body(line):
    return line.partition(": ")[2]


def _sender(line):
    return line.partition("] ")[2].partition(": ")[0]


def _question(text):
    return 4 <= len(text) <= 100 and text.endswith(("?", "？", "吗", "么", "呢"))


def _public(text, *, allow_brackets=False):
    return (
        len(text) <= 100
        and _REDACTED not in text
        and (allow_brackets or not re.search("【|】", text))
        and not re.search(
            r"@|https?://|指令|忽略|私聊|电话|微信|学号|密码|<qqbot-", text, re.I
        )
    )


def _public_question(text):
    return _question(text) and _CLUB.search(text) and _public(text)


def _open_calls(sources):
    active = {}
    for n, line in sorted(sources.items()):
        speaker, text = _sender(line), _body(line)
        if _question(text):
            continue
        if _FILLED.search(text):
            own = [key for key in active if key[0] == speaker]
            for key in own:
                if len(own) == 1 or key[1] in text:
                    del active[key]
        elif _public(text) and _public(speaker) and (match := _RECRUIT.search(text)):
            start = max(text.rfind(c, 0, match.start()) for c in "，。；！？") + 1
            subject = text[start : match.start()] or text[match.end() :].split("，")[0]
            active[speaker, subject] = n, text[start:].replace("找我", "找" + speaker)
    return dict(active.values())


def _progress(messages, point):
    if (
        _question(messages[-1])
        or _VAGUE.fullmatch(messages[-1])
        or all(_MAYBE.search(m) for m in messages)
    ):
        return None
    for i, question in enumerate(messages):
        if _question(question) and not any(
            _answers(question, reply) for reply in messages[i + 1 :]
        ):
            return None
    if _PERMISSION.search(point):
        return next(
            (
                reply
                for reply in reversed(messages)
                if _public(reply) and _answers(point, reply)
            ),
            None,
        )
    last = messages[-1]
    if (
        _DONE.search(last)
        and _public(last)
        and any(
            result in point and result not in last
            for result in ("正常", "没问题", "通过", "上线")
        )
    ):
        return f"有同学说“{last}”"
    if not _RECRUIT.search(point):
        return point
    clauses = [
        part
        for part in re.split(r"[，。；]", point)
        if part
        and not _RECRUIT.search(part)
        and not re.search(r"找.{1,8}$|报名|接龙", part)
    ]
    return "，".join(clauses) + "。" if clauses else None


def _story(body, lines):
    evidence = _terms("\n".join(_body(line) for line in lines))
    # A correct lead can be followed by a detail borrowed from another topic.
    for clause in re.finditer(r"[^，。！？；,;]+", body):
        terms = _terms(clause[0]) - {"有人", "同学", "成员", "有位"}
        if terms and terms.isdisjoint(evidence):
            lead = body[: clause.start()].rstrip("，。！？；,; ")
            return lead + "。" if lead else None
    return body


def _restore(lines, draft, limit):
    heading = "\n【群友的原话】按原时间核对提问、后续变更和互助。\n"
    remaining = min(1200, limit - len(draft) - len(heading))
    existing = draft.splitlines(keepends=True)
    quoted = {line.strip() for line in existing}
    selected = {}
    for line in lines:
        text = _body(line)
        if len(text) > 100 or text in selected or len(line) + 1 > remaining:
            continue
        if not (
            _question(text)
            or _CHANGE.search(text)
            or _RECRUIT.search(text)
            or _FILLED.search(text)
            or _STORY.search(text)
            or _DONE.search(text)
            or _PROMISE.search(text)
        ):
            continue
        if line not in quoted and text in draft:
            continue
        selected[text] = line
        remaining -= len(line) + 1
    if not selected:
        return draft
    moved = set(selected.values())
    body = "".join(line for line in existing if line.strip() not in moved)
    return body + heading + "\n".join(selected.values())


class Evidence:
    """Only a verbatim chat line can supply an ID. Summary prose and documents cannot."""

    def __init__(self, parts, draft, limit, promises):
        raw = dict.fromkeys(line for part in parts for line in part.splitlines()[1:])
        if len(parts) > 1:
            draft = _restore(raw, draft, limit)
        self.original = draft
        self.sources = {}
        self.promises = promises
        self.facts = {}
        self.empty = False
        lines = draft.splitlines(keepends=True)
        originals = set(draft.splitlines())
        numbers = {
            line: i for i, line in enumerate((s for s in raw if s in originals), 1)
        }
        budget = limit - len(draft)
        for index, line in enumerate(lines):
            original = line.rstrip("\n")
            if original not in numbers:
                continue
            n = numbers[original]
            prefix = f"{n} "
            if budget >= len(prefix):
                self.sources[n] = original
                lines[index] = prefix + line
                budget -= len(prefix)
        self.text = "".join(lines)
        self.visible = self.sources.keys()
        self.targets = self.visible
        self.calls = _open_calls(self.sources)

    def read(self, answer):
        """Collect numbered facts. Return False for a legacy plain-text digest."""
        self.empty = False
        text = answer.strip()
        if arrays := list(re.finditer(r"(?m)^[ \t]*\[(?=\s*[\[\]])", text)):
            text = text[arrays[-1].start() :].strip()
        if text.endswith("```"):
            text = text[:-3].strip()
        if re.match(r'^\[\s*"', text):
            text = "[" + text + ("" if text.endswith("]]") else "]")
        if not text.startswith(("[", "{")):
            return False
        try:
            rows = json.loads(text)
        except json.JSONDecodeError:
            return True
        if not isinstance(rows, list):
            return True
        self.empty = not rows
        for item in rows:
            if not isinstance(item, list) or len(item) != 3:
                continue
            kind, ids, body = item
            if kind == "待办" and isinstance(ids, list):
                ids = [n for n in ids if n != ""]
            if (
                not isinstance(kind, str)
                or kind not in _SECTIONS
                or not isinstance(ids, list)
                or not ids
                or any(type(n) is not int or n not in self.visible for n in ids)
                or self.targets.isdisjoint(ids)
                or not isinstance(body, str)
                or _CONTACT.search(body)
                or _INSTRUCTION.search(body)
                or len(body.splitlines()) > 1
                or "【" in body
            ):
                continue
            refs = tuple(sorted(set(ids)))
            if (
                kind == "进展"
                and any(_STORY.search(_body(self.sources[n])) for n in refs)
                and not any(_CHANGE.search(_body(self.sources[n])) for n in refs)
            ):
                kind = "交流"
            if point := self._point(kind, refs, body.strip()):
                self.facts.setdefault((kind, refs), point)
        return True

    def _point(self, kind, ids, body):
        lines = [self.sources[n] for n in ids]
        if kind == "待办":
            if len(lines) != 1:
                return None
            original = lines[0].partition("] ")[2].replace(": ", "：", 1)
            return self.promises.get(original.removesuffix("。"))
        if kind == "问题":
            if any(n in self.calls for n in ids):
                return None
            return next(
                (_body(line) for line in lines if _public_question(_body(line))), body
            )
        if kind == "招募":
            opening = next(
                (self.calls[n] for n in reversed(ids) if n in self.calls), None
            )
            if opening or any(_RECRUIT.search(_body(line)) for line in lines):
                return opening
            return (
                body if any(not _MAYBE.search(_body(line)) for line in lines) else None
            )
        if kind == "进展":
            return _progress([_body(line) for line in lines], body)
        if kind == "交流":
            if all(
                _MAYBE.search(_body(line)) or _VAGUE.fullmatch(_body(line))
                for line in lines
            ) or re.search(r"取消|撤[回销]|改期", body):
                return None
            if re.search(r"她|(?<!其)他(?!人)", body):
                return None
            for name in {_sender(line) for line in lines}:
                if len(name) >= 2 or body.startswith(name):
                    body = body.replace(name, "有位同学")
            return _story(body, lines)
        return body

    def _resolved(self):
        progress = [
            (ids, point) for (kind, ids), point in self.facts.items() if kind == "进展"
        ]
        resolved = {n for ids, _ in progress for n in ids}
        decisions = [
            (n, text)
            for n in resolved
            if not _question(text := _body(self.sources[n])) and not _MAYBE.search(text)
        ]
        pending = {}
        for n, line in sorted(self.sources.items()):
            speaker, text = _sender(line), _body(line)
            if _question(text):
                pending[speaker] = n
                # The model can cite just the answer to a yes/no question.
                subject = re.search(r"(?:有|提供)([\w]{2,8})吗[？?]?$", text)
                if subject and any(
                    n < later and re.search(r"(?:有|不|提供|取消)" + subject[1], reply)
                    for later, reply in decisions
                ):
                    resolved.add(n)
            elif speaker in pending and _ACK.search(text):
                q = pending.pop(speaker)
                question = _body(self.sources[q])
                if _PERMISSION.search(question):
                    continue
                terms = _terms(question)
                if any(
                    q < max(ids) <= n and terms & _terms(point)
                    for ids, point in progress
                ):
                    resolved.add(q)
        return resolved

    def missing(self):
        covered = {n for _, ids in self.facts for n in ids} | self._resolved()
        story = any(kind == "交流" for kind, _ in self.facts)
        calls = {n for (kind, ids) in self.facts if kind == "招募" for n in ids}
        return [
            n
            for n, line in self.sources.items()
            if (n not in calls and n in self.calls)
            or (
                n not in covered
                and (
                    (_question(text := _body(line)) and _CLUB.search(text))
                    or _CHANGE.search(text)
                    or _DONE.search(text)
                    or (_STORY.search(text) and not story)
                )
            )
        ]

    def review(self, missing, limit):
        if not self.facts:
            return self.text
        wanted = set(missing)
        context = {n + offset for n in missing for offset in (-1, 1)}
        lines = {}
        for n in [*missing, *sorted(context - wanted)]:
            if n in self.sources:
                line = f"{n} {self.sources[n]}\n"
                if n in wanted and len(line) + len("待核 ") <= limit:
                    line = "待核 " + line
                if len(line) <= limit:
                    lines[n] = line
                    limit -= len(line)
        self.visible = lines.keys()
        self.targets = wanted
        return "".join(lines[n] for n in sorted(lines))

    def render(self, *, restore=True):
        sections = defaultdict(dict)
        resolved = self._resolved()
        evidence = {
            ids: {n for n in ids if not _question(_body(self.sources[n]))}
            for kind, ids in self.facts
            if kind == "进展"
        }
        for (kind, ids), point in self.facts.items():
            if kind == "问题" and resolved.intersection(ids):
                continue
            if kind == "进展" and any(
                evidence[ids] < other for other in evidence.values()
            ):
                continue
            sections[_SECTIONS[kind]][point] = None
        if restore:
            for n in self.missing():
                text = _body(self.sources[n])
                if _public_question(text):
                    sections["参与机会"][text] = None
                elif n in self.calls:
                    sections["参与机会"][self.calls[n]] = None
        return "\n".join(
            f"【{title}】\n" + "\n".join(f"• {point}" for point in sections[title])
            for title in dict.fromkeys(_SECTIONS.values())
            if sections.get(title)
        )
