import re
from datetime import datetime

import pytest
from huaji_port.huaji.routing import PATTERN, Gate, parse_command
from huaji_port.huaji.services import (
    TZ,
    day_label,
    detail_text,
    next_text,
    schedule_text,
)
from huaji_port.huaji.state import State
from icalendar import Calendar


@pytest.mark.parametrize(
    "text,result",
    [
        ("日程", ("schedule", "")),
        ("日程 -1", ("schedule", "-1")),
        ("/schedule 2", ("schedule", "2")),
        ("/工单", ("tickets", "")),
        ("查询", ("mc", "")),
        ("帮助", ("help", "")),
        ("/公告 多词 公告内容", ("announce", "多词 公告内容")),
        ("日程\t2", ("schedule", "2")),
        ("日程详情 2　-1", ("detail", "2　-1")),
        ("总结 今天", ("summary", "今天")),
        ("事件 聊天", ("events", "聊天")),
        ("资讯 早报", ("news", "早报")),
        ("/ai hello world", ("ai", "hello world")),
        ("／问 你好", ("ai", "你好")),
        ("／next year", ("next", "year")),
        ("/事件 聊天 关", ("events", "聊天 关")),
        ("@nbtca-claw /最近日程", ("next", "")),
        ("@nbtca-claw  ／日程 2", ("schedule", "2")),
    ],
)
def test_commands(text, result):
    assert re.search(PATTERN, text)
    assert parse_command(text) == result


@pytest.mark.parametrize(
    "text",
    [
        "明天日程是什么",
        "查询一下",
        "工单已经处理",
        "hello",
        "问候",
        "aichat",
        "这是 ai 问题",
        "hj 工单",
        "滑稽 查询",
        "滑稽帮助",
        "hj",
        "滑稽",
        "@someone 日程",
        "@someone /未知命令",
        "@someone /ai hello",
        "@bot  /日程 2",
        "@nbtca-claw2 /公告 内容",
        "@someone",
    ],
)
def test_chat_does_not_trigger(text):
    assert not re.search(PATTERN, text)
    assert parse_command(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "next month",
        "next year",
        "next\nmonth",
        "next　year",
        "见面时间 next week",
        "公告 多词 公告内容",
        "问 hello",
        "事件 聊天 关",
        "事件 聊天 OFF",
        "事件 聊天 群",
        "日程 49",
        "日程 1_0",
        "日程详情",
        "日程详情 0",
        "日程详情 2 -129",
        "日程详情 2 3 4",
        "总结 明天",
        "早报 早报",
        "资讯 新闻",
        "帮助 我一下",
        "状态 还不错",
        "工单 还没关",
        "最近日程 有变",
        "查询 一下",
    ],
)
def test_ordinary_phrases_are_not_commands(text):
    assert parse_command(text) is None


def test_admission_scoped_dedup_and_busy():
    gate = Gate()
    assert gate.enter("group-a", "u", "id", 10)
    assert not gate.enter("group-a", "v", "id2", 10)
    gate.leave("group-a")
    assert not gate.enter("group-a", "u", "id", 0)
    assert gate.enter("group-b", "u", "id", 10)


ICS = b"""BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VEVENT\r
UID:weekly\r
DTSTART:20261101T010000Z\r
DTEND:20261101T020000Z\r
RRULE:FREQ=DAILY;COUNT=10\r
EXDATE:20261106T010000Z\r
SUMMARY:Repair meetup\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:cancelled\r
DTSTART:20261107T010000Z\r
DTEND:20261107T020000Z\r
STATUS:CANCELLED\r
SUMMARY:Do not show\r
END:VEVENT\r
END:VCALENDAR\r
"""


def test_calendar_recurring_timezone_exclusion_and_past():
    now = datetime(2026, 11, 5, 12, tzinfo=TZ)
    text = schedule_text(Calendar.from_ical(ICS), now, 1)
    assert "11-07 后天 周六 09:00 ~ 10:00" in text
    assert "11-06" not in text and "Do not show" not in text
    assert "11-05 今天" not in text
    assert "11-04 周三 09:00" in schedule_text(Calendar.from_ical(ICS), now, -1)


def test_calendar_queries_skip_placeholders_before_selecting_next():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:marked
DTSTART:20261127T123000Z
SUMMARY:NWDC
DESCRIPTION:[skip notification]
END:VEVENT
BEGIN:VEVENT
UID:tentative
DTSTART:20261127T123000Z
SUMMARY:NWDC （待定）
END:VEVENT
BEGIN:VEVENT
UID:repair
DTSTART:20261128T013000Z
SUMMARY:理工维修日
END:VEVENT
END:VCALENDAR"""
    now = datetime(2026, 11, 20, 15, tzinfo=TZ)
    cal = Calendar.from_ical(raw)
    for result in (schedule_text(cal, now, 2), next_text(cal, now)):
        assert "11-28 下周六 09:30" in result and "概要：理工维修日" in result
        assert "NWDC" not in result


LISTING = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:meeting
DTSTART:20261121T060000Z
DTEND:20261121T080000Z
SUMMARY:技术分享
LOCATION:图书馆 201
DESCRIPTION:会议链接 https://meeting.tencent.com/dm/abc<br>记得带电脑
END:VEVENT
BEGIN:VEVENT
UID:camp
DTSTART:20261123T010000Z
DTEND:20261124T090000Z
SUMMARY:训练营
DESCRIPTION:<a href="https://nbtca.space">报名页</a>
END:VEVENT
END:VCALENDAR"""


def test_schedule_list_numbers_entries_and_shows_links_like_dotnet():
    now = datetime(2026, 11, 20, 15, tzinfo=TZ)
    text = schedule_text(Calendar.from_ical(LISTING), now, 1)
    assert text == (
        "近1周的日程：\n"
        "#1 11-21 明天 周六 14:00 ~ 16:00\n"
        "    概要：技术分享\n"
        "    地点：图书馆 201\n"
        "    链接：https://meeting.tencent.com/dm/abc\n\n"
        "#2 11-23 下周一 09:00 ~ 11-24 下周二 17:00\n"
        "    概要：训练营\n"
        "    链接：https://nbtca.space\n\n"
        "发送「日程详情 序号」查看详细信息"
    )
    assert "「日程详情 序号 2」" in schedule_text(Calendar.from_ical(LISTING), now, 2)


def test_detail_and_next_show_cleaned_description():
    now = datetime(2026, 11, 20, 15, tzinfo=TZ)
    cal = Calendar.from_ical(LISTING)
    assert detail_text(cal, now, 1).endswith(
        "描述：会议链接 https://meeting.tencent.com/dm/abc\n记得带电脑"
    )
    assert detail_text(cal, now, 2).startswith("#2 11-23 下周一")
    assert "描述：[链接：报名页 ](https://nbtca.space)" in detail_text(cal, now, 2)
    assert detail_text(cal, now, 3) == "序号超出范围 [1,2]"
    assert next_text(cal, now).startswith("11-21 明天 周六 14:00")
    assert next_text(cal, datetime(2026, 12, 20, tzinfo=TZ)) == "没有日程"


def test_day_label_matches_dotnet_relative_words():
    now = datetime(2026, 11, 22, 10, tzinfo=TZ)
    assert day_label(now, now) == "11-22 今天 周日 10:00"
    assert day_label(datetime(2026, 11, 21, 9, tzinfo=TZ), now) == "11-21 上周六 09:00"
    assert day_label(datetime(2026, 11, 29, 9, tzinfo=TZ), now) == "11-29 下周日 09:00"
    assert day_label(datetime(2027, 1, 9, 9, tzinfo=TZ), now) == "2027-01-09 09:00"


def test_cooldown_reports_remaining_seconds():
    gate = Gate()
    assert gate.enter("g", "u", "1", 10) is True
    gate.leave("g")
    assert 9 < gate.enter("g", "u", "2", 10) <= 10
    assert gate.enter("g", "v", "3", 10) is True
    assert gate.enter("g", "u", "2", 10) is None


def test_notification_persistence_and_idempotency(tmp_path):
    path = tmp_path / "state.db"
    state = State(path)
    with pytest.raises(ValueError):
        state.enqueue("key", "target", "hello")
    state.bind("target")
    assert state.enqueue("key", "target", "hello") == "pending"
    assert state.enqueue("key", "target", "hello") == "pending"
    with pytest.raises(ValueError):
        state.enqueue("key", "target", "changed")
    state.close()
    state = State(path)
    assert state.next()[:3] == ("key", "target", "hello")
    state.unbind("target")
    assert state.next() is None
    state.close()


@pytest.mark.asyncio
async def test_calendar_parses_once_and_serves_cached_until_stale(monkeypatch):
    from huaji_port.huaji import services

    svc = services.Services({"calendar_enabled": True, "calendar_url": "https://x"})
    downloads = []

    async def download(url):
        downloads.append(url)
        return ICS

    monkeypatch.setattr(svc, "download", download)
    clock = [1000.0]
    monkeypatch.setattr(services.time, "monotonic", lambda: clock[0])
    first = await svc.calendar_data()
    assert await svc.calendar_data() is first
    clock[0] += services.CALENDAR_REFRESH + 1
    assert await svc.calendar_data() is first
    assert await svc.calendar_data(max_age=services.CALENDAR_REFRESH) is not first
    assert len(downloads) == 2


@pytest.mark.asyncio
async def test_calendar_failed_refresh_keeps_previous(monkeypatch):
    from huaji_port.huaji import services

    svc = services.Services({"calendar_enabled": True, "calendar_url": "https://x"})
    clock = [1000.0]
    monkeypatch.setattr(services.time, "monotonic", lambda: clock[0])

    async def ok(url):
        return ICS

    monkeypatch.setattr(svc, "download", ok)
    first = await svc.calendar_data()

    async def broken(url):
        raise OSError("down")

    monkeypatch.setattr(svc, "download", broken)
    clock[0] += services.CALENDAR_REFRESH + 1
    with pytest.raises(OSError):
        await svc.calendar_data(max_age=services.CALENDAR_REFRESH)
    assert await svc.calendar_data() is first
