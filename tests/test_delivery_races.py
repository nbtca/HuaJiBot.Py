"""Offline regressions for notification delivery, scheduling and shutdown."""

import asyncio
import hmac
import json
import sqlite3
from contextlib import suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.scheduler import CalendarReminders
from huaji_port.huaji.services import TZ
from huaji_port.huaji.webhooks import push_app
from icalendar import Calendar

pytestmark = pytest.mark.asyncio
A, B = "bot:GroupMessage:A", "bot:GroupMessage:B"
CLIENT = {"groups": [{"session": A}]}
JOIN = {"type": "player_join", "data": {"player_name": "Alex"}}
QUIT = {**JOIN, "type": "player_quit"}


@pytest_asyncio.fixture
async def bot(tmp_path):
    async def summarize(*args):
        await asyncio.sleep(0)  # Let other scheduled jobs run during the model call.
        return "digest"

    runtime = Runtime(
        {"allowed_sessions": [A, B], "news": {"enabled": False}, "summary": {}},
        None,
        tmp_path,
        AsyncMock(return_value=True),
        summarize,
        Mock(),
        send_receipt=AsyncMock(return_value=["join-id"]),
        recall=AsyncMock(),
    )
    try:
        yield runtime
    finally:
        await runtime.close()
        # Clean up even when a shutdown regression left workers or SQLite open.
        for task in runtime.tasks:
            task.cancel()
        await asyncio.gather(*runtime.tasks, return_exceptions=True)
        runtime.store.close()


async def test_calendar_change_during_fetch_discards_old_feed():
    now = datetime(2026, 11, 5, 12, tzinfo=TZ)
    rule = {"session": A, "mode": "whitelist", "keywords": ["Meeting"]}
    config = dict(calendar_enabled=True, calendar_url="old", calendar_reminders=[rule])

    async def fetch(**kwargs):
        url = config["calendar_url"]
        if url == "old":
            config.update(
                calendar_url="new", calendar_reminders=[{**rule, "session": B}]
            )
        return Calendar.from_ical(
            f"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:meeting
DTSTART:20261105T051500Z
DTEND:20261105T061500Z
SUMMARY:Meeting {url}
END:VEVENT
END:VCALENDAR""".encode()
        )

    enqueue = Mock()
    reminders = CalendarReminders(
        config, SimpleNamespace(calendar_data=fetch), enqueue, Mock()
    )
    await reminders.tick(now)
    enqueue.assert_not_called()
    await reminders.tick(now)
    enqueue.assert_called_once()
    assert enqueue.call_args.args[1] == B
    assert "Meeting new" in enqueue.call_args.args[2]


async def test_pruning_preserves_yesterday_for_all_scheduled_summaries(bot):
    now = datetime(2026, 11, 5, 0, 0, 30, tzinfo=TZ)
    bot.config["summary"].update(
        enabled=True, scheduled=True, sessions=[A, B], retention_days=1, min_messages=1
    )
    yesterday = now - timedelta(days=1, seconds=20)
    for origin in (A, B):
        bot.store.record(origin, "one", yesterday.timestamp(), "Alex", "hello")
    await bot.tick(now)
    await bot.delivery_once()
    await bot.delivery_once()
    assert sorted(call.args[0] for call in bot.send.await_args_list) == [A, B]


async def test_damaged_summary_counter_is_isolated_to_its_group(bot):
    now = datetime(2026, 11, 5, 0, 0, tzinfo=TZ)
    day = now - timedelta(days=1)
    bot.config["summary"].update(
        enabled=True, scheduled=True, sessions=[A, B], min_messages=1
    )
    for origin in (A, B):
        bot.store.record(origin, "one", day.timestamp(), "Alex", "hello")
    bot.store.set(f"summary:{day.date()}:{A}:attempts", "invalid")
    await bot.tick(now)
    assert bot.store.next()[1] == B
    assert bot.store.counts() == {"pending": 1}
    assert bot.last_prune == now.timestamp()


async def test_full_queue_quit_invalidates_join_and_allows_rejoin(bot):
    await bot.minecraft_event(CLIENT, JOIN)
    bot.store.bind(B)
    with bot.store.db as db:
        db.executemany(
            "INSERT INTO queue(id,origin,text,due,created) VALUES (?,?,'filler',0,0)",
            ((str(i), B) for i in range(999)),
        )
    assert bot.store.counts() == {"pending": 1000}
    with suppress(ValueError):  # A full queue may reject the recall or quit message.
        await bot.minecraft_event(CLIENT, QUIT)
    bot.store.unbind(B)
    for _ in range(3):  # Original join, possible recall and quit.
        await bot.delivery_once()
    bot.send_receipt.assert_not_awaited()
    await bot.minecraft_event(CLIENT, JOIN)
    await bot.delivery_once()
    bot.send_receipt.assert_awaited_once()


async def test_failed_completion_does_not_resend_acknowledged_join(bot):
    await bot.minecraft_event(CLIENT, JOIN)
    bot.store.db.execute("""CREATE TEMP TRIGGER reject_completion
        BEFORE UPDATE OF status ON queue WHEN NEW.status='sent'
        BEGIN SELECT RAISE(ABORT, 'completion failed'); END""")
    await bot.delivery_once()
    bot.send_receipt.assert_awaited_once()
    assert bot.store.counts() == {"pending": 1}
    assert bot.store.next() is None  # Failed completion must respect retry backoff.
    with bot.store.db as db:
        db.execute("DROP TRIGGER reject_completion")
        db.execute("UPDATE queue SET due=0 WHERE status='pending'")
    await bot.delivery_once()
    bot.send_receipt.assert_awaited_once()
    assert bot.store.counts() == {"sent": 1}
    await bot.minecraft_event(CLIENT, QUIT)
    await bot.delivery_once()
    bot.recall.assert_awaited_once_with(A, "join-id")


def assert_closed(bot):
    assert not bot.tasks and bot.runner is None
    with pytest.raises(sqlite3.ProgrammingError):
        bot.store.counts()


async def test_close_during_startup_leaves_no_live_workers(bot):
    started, resume = asyncio.Event(), asyncio.Event()
    runner = SimpleNamespace(cleanup=AsyncMock())

    async def start_http():
        started.set()
        await resume.wait()
        bot.runner = runner

    bot.start_http = start_http
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(bot.start())
        await started.wait()
        group.create_task(bot.close())
        await asyncio.sleep(0)  # Allow close to start, even if it waits for startup.
        resume.set()
    assert_closed(bot)
    runner.cleanup.assert_awaited_once()


async def test_cancelled_close_can_finish_cleanup(bot):
    sending, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(*args):
        sending.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await release.wait()

    bot.send = send
    bot.enqueue("pending", A, "message")
    async with asyncio.timeout(3):
        await bot.start()
        await sending.wait()
        async with asyncio.TaskGroup() as group:
            closing = group.create_task(bot.close())
            await stopping.wait()
            closing.cancel()
            release.set()
        await bot.close()
    assert_closed(bot)


@pytest.mark.parametrize(
    "method,extra", [("enqueue", ()), ("enqueue_parts", (0,)), ("accept", (0,))]
)
async def test_idle_worker_picks_up_direct_store_enqueue(bot, method, extra):
    sent = asyncio.Event()
    bot.send.side_effect = lambda *args: sent.set()
    bot.store.bind(A)
    await bot.start()
    await asyncio.sleep(0)  # Let the worker see an empty queue first.
    getattr(bot.store, method)("direct", A, "hello", *extra)
    await asyncio.wait_for(sent.wait(), 4)
    bot.send.assert_awaited_once_with(A, "hello")
    assert bot.store.counts() == {"sent": 1}


@pytest.mark.parametrize("payload", ["{", "[]", b"\xff"])
async def test_corrupt_recall_never_becomes_plain_text(bot, payload):
    await bot.minecraft_event(CLIENT, JOIN)
    await bot.delivery_once()
    await bot.minecraft_event(CLIENT, QUIT)
    key = bot.store.next()[0]
    with bot.store.db as db:
        db.execute("UPDATE queue SET payload=? WHERE id=?", (payload, key))
    await bot.delivery_once()
    bot.send.assert_not_awaited()
    bot.recall.assert_not_awaited()
    status, attempts = db.execute(
        "SELECT status,attempts FROM queue WHERE id=?", (key,)
    ).fetchone()
    assert status == "cancelled" or (status == "pending" and attempts > 0)


async def test_failed_send_cannot_resurrect_unbound_notification(bot):
    async def fail(*args):
        bot.store.unbind(A)
        raise ConnectionError

    bot.send = fail
    bot.enqueue("cancel", A, "message")
    await bot.delivery_once()
    assert bot.store.counts() == {"cancelled": 1}
    assert bot.store.next_due() is None


@pytest.mark.parametrize("path", ["/push", "/github"])
async def test_webhook_queue_pressure_is_retryable(bot, path):
    secret = "s" * 24
    cfg = {"enabled": True, "token": secret, "github_secret": secret}
    bot.config["github"] = {"enabled": True, "groups": {"default": [A]}}
    app = push_app(cfg, bot.enqueue, bot.github_event, bot.health.handle)
    body = {"id": "1", "session": A, "text": "hello"}
    if path == "/github":
        body = {
            "repository": {
                "full_name": "org/repo",
                "private": False,
                "default_branch": "main",
            },
            "sender": {"login": "user"},
            "ref": "refs/heads/main",
            "commits": [
                {"id": "abcdef123", "message": "Update", "modified": ["src/app.py"]}
            ],
        }
    raw = json.dumps(body).encode()
    headers = {
        "Authorization": "Bearer " + secret,
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "1",
        "X-Hub-Signature-256": "sha256="
        + hmac.digest(secret.encode(), raw, "sha256").hex(),
    }
    with bot.store.db as db:
        db.executemany(
            "INSERT INTO queue(id,origin,text,due,created) VALUES (?,'other','x',0,0)",
            ((str(i),) for i in range(1000)),
        )
    async with TestClient(TestServer(app)) as client:
        async with client.post(path, data=raw, headers=headers) as response:
            assert response.status == 503
            assert int(response.headers["Retry-After"]) > 0
        bot.store.finish("0", "sent")
        for _ in range(2):  # Retry and duplicate when full again.
            async with client.post(path, data=raw, headers=headers) as response:
                assert response.status == 202
        assert bot.store.counts() == {"pending": 1000, "sent": 1}
