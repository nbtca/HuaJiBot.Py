import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from huaji_port.huaji import scheduler, services
from huaji_port.huaji.business import calendar_notifications
from huaji_port.huaji.outbox import Outbox
from huaji_port.huaji.services import TZ, expand_calendar, occurrences
from huaji_port.huaji.state import QueueFull
from icalendar import Calendar

NOW = datetime(2026, 12, 28, 10, tzinfo=TZ)
HOUR = timedelta(hours=1)


def calendar(*events):
    body = "".join(f"BEGIN:VEVENT\n{event}\nEND:VEVENT\n" for event in events)
    return Calendar.from_ical(f"BEGIN:VCALENDAR\nVERSION:2.0\n{body}END:VCALENDAR")


@pytest.mark.parametrize(
    "start,until",
    [
        (":20261226T100000", "20261228T100000"),
        (":20261226T100000", "20261228T020000Z"),
        (";TZID=Asia/Tokyo:20261226T110000", "20261228T110000"),
        (":20261226T020000Z", "20261228T020000"),
    ],
)
def test_until_inclusive_and_other_events_survive(start, until):
    cal = calendar(
        f"UID:repeat\nDTSTART{start}\nRRULE:FREQ=DAILY;UNTIL={until}\nDURATION:PT1H",
        "UID:other\nDTSTART:20261228T110000",
    )
    raw = cal.to_ical()
    rows = occurrences(cal, NOW - 48 * HOUR, NOW + 48 * HOUR)
    assert [(begin, end) for begin, end, _ in rows] == [
        (NOW - 48 * HOUR, NOW - 47 * HOUR),
        (NOW - 24 * HOUR, NOW - 23 * HOUR),
        (NOW, NOW + HOUR),
        (NOW + HOUR, NOW + HOUR),
    ]
    assert cal.to_ical() == raw


def test_floating_until_just_before_start_excludes_that_day():
    cal = calendar("UID:early\nDTSTART:20261227T100000")
    event = cal.walk("VEVENT")[0]
    event.add("RRULE", {"FREQ": "DAILY", "UNTIL": datetime(2026, 12, 28, 9, 59, 59)})
    rows = occurrences(cal, NOW - 24 * HOUR, NOW + HOUR)
    assert [begin for begin, _, _ in rows] == [NOW - 24 * HOUR]


def test_moved_duration_overlaps_and_replaces_original_and_drives_end_alert():
    cal = calendar(
        "UID:moved\nDTSTART:20261227T103000\nRRULE:FREQ=DAILY;COUNT=2\nDURATION:PT1H",
        "UID:moved\nRECURRENCE-ID:20261228T103000\nDTSTART:20261228T090500\nDURATION:PT1H",
        "UID:plain\nDTSTART:20261228T090500\nDURATION:PT1H",
        "UID:ended\nDTSTART:20261228T090000\nDURATION:PT1H",
        "UID:later\nDTSTART:20261228T110000",
        "UID:instant\nDTSTART:20261228T100000",
    )
    events = expand_calendar(cal, NOW, NOW + HOUR)
    assert sorted(str(e["UID"]) for e in events) == ["instant", "moved", "plain"]
    assert all("DURATION" not in e for e in events)
    end = NOW + timedelta(minutes=5)
    assert [row[:2] for row in occurrences(cal, NOW, NOW + HOUR)] == [
        (end - HOUR, end),
        (end - HOUR, end),
        (NOW, NOW),
    ]
    jobs = list(calendar_notifications(events, [{"session": "group"}], NOW, {}))
    assert len(jobs) == 2
    assert all(":end:" in key and due == NOW.timestamp() for key, _, _, due in jobs)


def reminders(fetch, enqueue, log, *groups):
    config = {
        "calendar_enabled": True,
        "calendar_url": "https://example.invalid",
        "calendar_reminders": [{"session": group} for group in groups],
    }
    return scheduler.CalendarReminders(
        config, SimpleNamespace(calendar_data=fetch), enqueue, log
    )


@pytest.mark.asyncio
async def test_queue_full_and_oversized_event_do_not_block_other_groups():
    cal = calendar(
        "UID:huge\nDTSTART:20261228T110000\nDESCRIPTION:" + "x" * 60000,
        "UID:ok\nDTSTART:20261228T110000",
    )
    store, log = Mock(), Mock()
    store.accept.side_effect = [QueueFull("private"), True]
    outbox = Outbox(store, lambda origin: True, None, log)
    worker = reminders(AsyncMock(return_value=cal), outbox.enqueue, log, "a", "b")
    await worker.tick(NOW)
    assert [call.args[1] for call in store.accept.call_args_list] == ["a", "b"]
    assert all(":ok:" in call.args[0] for call in store.accept.call_args_list)
    assert "ValueError" in str(log.call_args_list)
    assert "QueueFull" in str(log.call_args_list)
    assert "private" not in str(log.call_args_list)


@pytest.mark.asyncio
async def test_freshness_ignores_cache_hits_and_failed_refresh_fallback(monkeypatch):
    cal = calendar("UID:ok\nDTSTART:20261228T110000")
    fetch = AsyncMock(side_effect=[cal, cal, TimeoutError(), cal, calendar()])
    enqueue = Mock()
    worker = reminders(fetch, enqueue, Mock(), "group")
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: stamp))
    assert worker.last_success_at is worker.last_failure_at is None
    for stamp in (100, 160, 340):
        await worker.tick(NOW)
    assert enqueue.call_count == 3
    assert (worker.last_success_at, worker.last_failure_at) == (100, 340)
    stamp = 400
    await worker.tick(NOW)
    assert (worker.last_success_at, worker.last_failure_at) == (400, 340)


@pytest.mark.asyncio
async def test_java_shares_status_per_address_and_drains_queued_work(monkeypatch):
    started = asyncio.Queue()
    release = asyncio.Event()

    async def query():
        started.put_nowait(True)
        await release.wait()
        return SimpleNamespace(players=SimpleNamespace(online=3))

    lookup = AsyncMock(return_value=SimpleNamespace(async_status=query))
    monkeypatch.setattr(services.JavaServer, "async_lookup", lookup)
    targets = [{"name": str(i), "address": f"{i}.invalid"} for i in range(6)]
    service = services.Services(
        {"minecraft_enabled": True, "minecraft_servers": targets}
    )
    first = asyncio.create_task(service.minecraft_status(targets[0]))
    async with asyncio.timeout(3):
        await started.get()
        other = asyncio.create_task(
            service.minecraft_status({**targets[0], "name": "alias"})
        )
        await asyncio.sleep(0)
        release.set()
        assert await first == "0：3 人在线"
        assert await other == "alias：3 人在线"
        lookup.assert_awaited_once()
        release.clear()
        batch = asyncio.create_task(service.minecraft())
        for _ in range(4):
            await started.get()
        await service.close()
        with pytest.raises(asyncio.CancelledError):
            await batch
    assert lookup.await_count == 5
    assert not service.inflight
