import re
from datetime import datetime

import pytest
from huaji_port.huaji.routing import PATTERN, Gate, parse_command
from huaji_port.huaji.services import TZ, calendar_text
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
        ("公告 多词 公告内容", ("announce", "多词 公告内容")),
        ("日程\t2", ("schedule", "2")),
        ("ai hello world", ("ai", "hello world")),
        ("@nbtca-claw /最近日程", ("next", "")),
        ("@bot  /日程 2", ("schedule", "2")),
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
        "@someone",
    ],
)
def test_chat_does_not_trigger(text):
    assert not re.search(PATTERN, text)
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
    text = calendar_text(Calendar.from_ical(ICS), now, 7)
    assert "11-07 09:00" in text
    assert "11-06" not in text and "Do not show" not in text
    assert "11-05 09:00" not in text
    assert "11-04 09:00" in calendar_text(Calendar.from_ical(ICS), now, -7)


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
    for only_next in (False, True):
        result = calendar_text(Calendar.from_ical(raw), now, 30, only_next)
        assert "11-28 09:30 · 理工维修日" in result
        assert "NWDC" not in result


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
