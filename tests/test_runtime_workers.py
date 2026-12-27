"""End-to-end checks for the runtime's worker and persistence boundaries."""

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.scheduler import CalendarReminders, Scheduler
from huaji_port.huaji.services import TZ
from huaji_port.huaji.state import QueueFull
from icalendar import Calendar

GROUP = "bot:GroupMessage:test"
NOW = datetime(2026, 11, 5, 12, tzinfo=TZ)
pytestmark = pytest.mark.asyncio


def make(path, send=None, **kwargs):
    config = normalize({"allowed_sessions": [GROUP]})
    return Runtime(
        config,
        None,
        path,
        send or AsyncMock(return_value=True),
        AsyncMock(),
        Mock(),
        **kwargs,
    )


@pytest_asyncio.fixture
async def bot(tmp_path):
    runtime = make(tmp_path)
    try:
        yield runtime
    finally:
        await runtime.close()


async def test_idle_worker_wakes_for_new_earlier_delivery(bot, monkeypatch):
    waiting = asyncio.Event()
    sent = asyncio.Event()
    next_due = bot.store.next_due

    def deadline():
        waiting.set()
        return next_due()

    monkeypatch.setattr(bot.store, "next_due", deadline)
    bot.send.side_effect = lambda *args: sent.set()
    bot.enqueue("later", GROUP, "later", due=time.time() + 600)
    await bot.start()
    tasks = tuple(bot.tasks)
    await bot.start()
    assert tuple(bot.tasks) == tasks
    async with asyncio.timeout(2):
        await waiting.wait()
        assert bot.enqueue("sooner", GROUP, "first")
        assert bot.enqueue("sooner", GROUP, "edited")
        await sent.wait()
    bot.send.assert_awaited_once_with(GROUP, "first")
    assert bot.store.counts() == {"pending": 1, "sent": 1}
    await bot.close()
    assert not bot.tasks and all(task.done() for task in tasks)


async def test_worker_observes_deadline_without_another_enqueue(bot):
    sent = asyncio.Event()
    bot.send.side_effect = lambda *args: sent.set()
    due = time.time() + 0.05
    bot.enqueue("timer", GROUP, "message", due=due)
    await bot.start()
    await asyncio.wait_for(sent.wait(), 2)
    assert time.time() >= due
    assert bot.store.counts() == {"sent": 1}


async def test_simultaneous_manual_drains_cannot_double_send(bot):
    async def yield_once(*args):
        await asyncio.sleep(0)
        return True

    bot.send.side_effect = yield_once
    bot.enqueue("single", GROUP, "text")
    results = await asyncio.gather(*(bot.delivery_once() for _ in range(10)))
    assert results.count(True) == 1
    bot.send.assert_awaited_once()
    assert bot.store.counts() == {"sent": 1}


async def test_cancellation_preserves_unfinished_notification_for_restart(tmp_path):
    started = asyncio.Event()

    async def blocked(origin, text):
        started.set()
        await asyncio.Future()

    first = make(tmp_path, blocked)
    first.enqueue("persist", GROUP, "content")
    await first.start()
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        await first.close()

    second = make(tmp_path)
    try:
        assert second.store.next() == ("persist:0", GROUP, "content", 0)
        await second.delivery_once()
        second.send.assert_awaited_once_with(GROUP, "content")
    finally:
        await second.close()


async def test_start_failure_closes_database_and_leaves_no_workers(bot):
    bot.config["push_api"].update(enabled=True, token="short")
    with pytest.raises(ValueError, match="token"):
        await bot.start()
    assert not bot.tasks and bot.runner is None
    with pytest.raises(sqlite3.ProgrammingError):
        bot.store.counts()
    with pytest.raises(RuntimeError, match="closed"):
        await bot.start()


async def test_delivery_rechecks_authorization_and_news_subscriptions(bot):
    bot.news.sessions.add(GROUP)
    bot.enqueue("news:juya:today", GROUP, "today")
    bot.store.set("juya:at:" + GROUP, False)
    await bot.delivery_once()
    bot.enqueue("any", GROUP, "private")
    bot.config["allowed_sessions"].clear()
    await bot.delivery_once()
    assert bot.store.counts() == {"cancelled": 2}
    bot.send.assert_not_awaited()


async def test_duplicate_github_ingress_shares_render_and_shortening(tmp_path):
    bot = make(tmp_path, send_media=AsyncMock())
    bot.config["github"].update(enabled=True, groups={"default": [GROUP]})
    body = {
        "action": "opened",
        "repository": {"full_name": "org/repo", "private": False},
        "sender": {"login": "user"},
        "issue": {
            "title": "test",
            "number": 1,
            "html_url": "https://example.invalid/1",
        },
    }
    rendering, shortening = asyncio.Event(), asyncio.Event()

    async def render(post):
        rendering.set()
        await shortening.wait()
        return str(tmp_path / "card.png")

    async def shorten(url):
        shortening.set()
        await rendering.wait()
        return "short"

    view = bot.github_presentation
    view.card, view.shorten = (
        AsyncMock(side_effect=render),
        AsyncMock(side_effect=shorten),
    )
    try:
        async with asyncio.timeout(3):
            await asyncio.gather(
                bot.github_event("issues", body, "id"),
                bot.github_mq_event(
                    {
                        "type": "webhook",
                        "data": {
                            "headers": {
                                "X-GitHub-Event": "issues",
                                "X-GitHub-Delivery": "id",
                            },
                            "body": body,
                        },
                    }
                ),
            )
        view.card.assert_awaited_once()
        view.shorten.assert_awaited_once()
        assert bot.store.counts() == {"pending": 1}
        assert bot.store.next()[2] == "short"
    finally:
        await bot.close()


async def test_full_queue_does_not_create_phantom_join(bot):
    client = {"groups": [{"session": GROUP}]}
    packet = {"type": "player_join", "data": {"player_name": "Alex"}}
    with bot.store.db:
        bot.store.db.executemany(
            "INSERT INTO queue (id,origin,text,due,created) VALUES (?,?,'text',0,0)",
            ((str(i), GROUP) for i in range(1000)),
        )
    with pytest.raises(ValueError, match="queue is full"):
        await bot.minecraft_event(client, packet)
    assert not bot.store.db.execute(
        "SELECT key FROM kv WHERE key LIKE 'mc-%'"
    ).fetchall()
    bot.store.finish("0", "sent")
    await bot.minecraft_event(client, packet)
    assert bot.store.counts()["pending"] == 1000


async def test_local_game_ids_need_no_permanent_marker_but_survive_restart(tmp_path):
    client = {"groups": [{"session": GROUP}, {"session": GROUP}]}
    packet = {"type": "player_chat", "data": {"player_name": "Alex", "message": "hi"}}
    bot = make(tmp_path)
    try:
        # Two identical packets are legitimate. Merge repeated routes within each one.
        for _ in range(2):
            await bot.minecraft_event(client, packet)
        await bot.minecraft_event(
            client, {"type": "player_join", "data": {"player_name": "Alex"}}
        )
        bot.enqueue("push:external", GROUP, "persistent")
        assert bot.store.counts() == {"pending": 4}
        assert bot.store.namespace("accepted:") == {"push:external": True}
    finally:
        await bot.close()

    recovered = make(tmp_path, send_receipt=AsyncMock(return_value=["id"]))
    try:
        for _ in range(4):
            assert await recovered.delivery_once()
        assert recovered.store.counts() == {"sent": 4}
        recovered.send_receipt.assert_awaited_once()
        assert recovered.send.await_count == 3
        assert recovered.store.namespace("accepted:") == {"push:external": True}
    finally:
        await recovered.close()


async def test_deferred_recall_is_recovered_after_queue_pressure_and_restart(tmp_path):
    client = {"groups": [{"session": GROUP}]}
    player = {"data": {"player_name": "Alex"}}
    bot = make(tmp_path, send_receipt=AsyncMock(return_value=["id"]))
    try:
        await bot.minecraft_event(client, {**player, "type": "player_join"})
        await bot.delivery_once()
        with bot.store.db:
            bot.store.db.executemany(
                "INSERT INTO queue (id,origin,text,due,created) VALUES (?,'other','text',0,0)",
                ((str(i),) for i in range(1000)),
            )
        with pytest.raises(QueueFull):
            await bot.minecraft_event(client, {**player, "type": "player_quit"})
        bot.store.unbind("other")
    finally:
        await bot.close()
    recovered = make(tmp_path, recall=AsyncMock())
    try:
        await recovered.tick(NOW)
        await recovered.delivery_once()
        recovered.recall.assert_awaited_once_with(GROUP, "id")
        assert not recovered.store.namespace("mc-deferred-recall:")
    finally:
        await recovered.close()


async def test_slow_and_failed_jobs_do_not_block_other_ticks():
    start, release = asyncio.Event(), asyncio.Event()
    calls = []
    log = Mock()

    async def slow(now):
        calls.append(("slow", now))
        start.set()
        await release.wait()

    async def normal(now):
        calls.append(("normal", now))

    async def broken(now):
        raise OSError("local-only detail")

    jobs = Scheduler([slow, normal, broken], log)
    first = asyncio.create_task(jobs.tick(NOW))
    try:
        async with asyncio.timeout(2):
            await start.wait()
            await jobs.tick(NOW + timedelta(minutes=1))
        assert not first.done()
        assert [name for name, _ in calls] == ["slow", "normal", "normal"]
        assert log.call_count == 2
        assert "OSError" in str(log.call_args_list) and "local-only" not in str(
            log.call_args_list
        )
    finally:
        release.set()
        await first


async def test_cached_calendar_refreshes_time_rules_day_and_feed(monkeypatch):
    from huaji_port.huaji import scheduler

    expand = Mock(wraps=scheduler.expand_calendar)
    monkeypatch.setattr(scheduler, "expand_calendar", expand)
    raw = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:meeting
DTSTART:20261105T051600Z
DTEND:20261105T061600Z
SUMMARY:Meeting
END:VEVENT
END:VCALENDAR"""
    rule = {"session": GROUP, "mode": "whitelist", "keywords": ["Meeting"]}
    config = {
        "calendar_url": "url",
        "calendar_enabled": True,
        "calendar_reminders": [rule],
    }
    service = SimpleNamespace(
        calendar_data=AsyncMock(return_value=Calendar.from_ical(raw))
    )
    enqueue = Mock()
    reminders = CalendarReminders(config, service, enqueue, Mock())
    await reminders.tick(NOW)
    enqueue.assert_not_called()
    await reminders.tick(NOW + timedelta(minutes=1))
    enqueue.assert_called_once()
    config["calendar_reminders"] = [{**rule, "keywords": ["other"]}]
    await reminders.tick(NOW + timedelta(minutes=2))
    enqueue.assert_called_once()
    assert expand.call_count == 1
    service.calendar_data.return_value = Calendar.from_ical(
        raw.replace(b"Meeting", b"other")
    )
    await reminders.tick(NOW + timedelta(minutes=3))
    assert enqueue.call_count == 2
    await reminders.tick(NOW + timedelta(days=1))
    assert expand.call_count == 3
