import asyncio
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.news import CACHE
from test_news import DAY, GROUP, NOW, XML, make

pytestmark = pytest.mark.asyncio


@pytest.fixture
def bot(tmp_path):
    runtime = make(tmp_path)
    with closing(runtime.store):
        yield runtime


async def test_tick_batches_subscriptions_and_daily_markers(bot):
    groups = [f"qq:GroupMessage:{i}" for i in range(1, 101)]
    bot.config["allowed_sessions"] = groups
    bot.news.sessions.update(groups)
    bot.store.set_many({f"accepted:news:juya:{DAY}:{g}": True for g in groups})
    queries = []
    bot.store.db.set_trace_callback(queries.append)
    await bot.news.tick(NOW)
    bot.store.db.set_trace_callback(None)
    assert len(queries) == 2
    assert bot.services.http.calls == 0
    assert not bot.store.next()


async def test_legacy_overrides_apply_to_ranking_and_delivery(bot, monkeypatch):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    bad, muted = "qq:GroupMessage:2", "qq:GroupMessage:3"
    bot.config["allowed_sessions"] = [bad, muted, GROUP]
    bot.news.sessions.update([bad, muted])
    bot.store.set("juya:at:" + muted, False)
    bot.store.set("juya:at:" + GROUP, "22:00")
    with bot.store.db:
        bot.store.db.execute(
            "INSERT INTO kv(key,value) VALUES (?, '{')", ("juya:at:" + bad,)
        )
    items = "".join(f"<li>工具{i}更新</li>" for i in range(15))
    bot.services.http.data = XML.replace(b"<ul>", b"<ul>" + items.encode())
    bot.news.llm = AsyncMock(return_value=str(list(range(16))))
    await bot.news.tick(NOW)
    assert bot.news.llm.await_args.args[0] == GROUP
    assert bot.store.counts() == {"pending": 1}
    assert bot.store.next()[1] == GROUP
    bot.store.set("juya:at:" + GROUP, False)
    await bot.delivery_once()
    bot.send.assert_not_awaited()
    assert bot.store.counts() == {"cancelled": 1}


async def test_oversized_feed_stops_reading_and_keeps_cache(bot):
    async def chunks(size):
        yield XML.ljust(4_000_000)
        yield b" "
        pytest.fail("read past the feed limit")

    bot.services.http.iter_chunked = chunks
    bot.store.set(CACHE, {"issues": {DAY: "cached"}})
    assert await bot.news.refresh() == {DAY: "cached"}
    assert bot.store.get(CACHE)["failures"] == 1


async def test_cancelled_card_keeps_lock_until_write_finishes(bot, monkeypatch):
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()

    def render(*args):
        loop.call_soon_threadsafe(started.set)
        release.wait(5)

    monkeypatch.setattr("huaji_port.huaji.news.render_news", render)
    task = asyncio.create_task(bot.news.card(DAY, "today"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert bot.news.card_lock.locked()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not bot.news.card_lock.locked()
