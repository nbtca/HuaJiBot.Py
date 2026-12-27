import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

ORIGIN = "test:GroupMessage:private"
NOW = datetime(2026, 12, 24, tzinfo=TZ)
KEY = f"summary:2026-12-23:{ORIGIN}"


def scheduled_bot(path, model, *, log=None, **options):
    summary = {
        "enabled": True,
        "scheduled": True,
        "sessions": [ORIGIN],
        "min_messages": 1,
        **options,
    }
    cfg = {"allowed_sessions": [ORIGIN], "summary": summary}
    bot = Runtime(cfg, None, path, None, model, log if log else lambda _: None)
    bot.store.record(ORIGIN, "id", NOW.timestamp() - 60, "member", "private message")
    return bot


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2])
async def test_cancelled_first_attempt_is_durable_before_model_returns(tmp_path, limit):
    started = asyncio.Event()

    async def blocked(*_):
        started.set()
        await asyncio.Future()

    bot = scheduled_bot(tmp_path, blocked, max_retries=limit)
    task = asyncio.create_task(bot.summary_tick(NOW))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert bot.store.get(KEY + ":attempts") == 1
        assert bot.store.get(KEY + ":retry") == (NOW.timestamp() if limit > 1 else 0)
        assert bot.summary_failures(NOW) == 0
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await bot.close()

    model = AsyncMock(return_value="report")
    bot = scheduled_bot(tmp_path, model, max_retries=limit)
    later = NOW + timedelta(hours=1)
    assert bot.summary_failures(later) == 1
    await bot.summary_tick(later)
    await bot.summary_tick(later)
    assert model.await_count == limit - 1
    assert bot.store.get(KEY + ":attempts") == limit
    assert bot.store.counts() == ({"pending": 1} if limit > 1 else {})
    assert bot.summary_failures(later) == int(limit == 1)
    await bot.close()


@pytest.mark.asyncio
async def test_after_two_failures_the_last_attempt_survives_restart(tmp_path):
    offline = AsyncMock(side_effect=ConnectionError())
    bot = scheduled_bot(tmp_path, offline)
    await bot.summary_tick(NOW)
    await bot.summary_tick(NOW + timedelta(minutes=1))
    await bot.summary_tick(NOW + timedelta(minutes=2))
    assert offline.await_count == 2
    await bot.close()

    online = AsyncMock(return_value="report")
    bot = scheduled_bot(tmp_path, online)
    await bot.summary_tick(NOW + timedelta(hours=6))
    online.assert_not_awaited()
    later = NOW + timedelta(hours=13)
    assert bot.summary_failures(later) == 1
    await bot.summary_tick(later)
    await bot.summary_tick(later)
    online.assert_awaited_once()
    assert bot.store.counts() == {"pending": 1}
    assert bot.summary_failures(later) == 0
    await bot.close()


@pytest.mark.asyncio
async def test_exhausted_summary_reports_only_the_date_and_error_type(tmp_path):
    log = []
    model = AsyncMock(side_effect=ConnectionError("private message"))
    bot = scheduled_bot(tmp_path, model, log=log.append)
    await bot.summary_tick(NOW)
    assert bot.summary_failures(NOW) == 1
    await bot.summary_tick(NOW)
    await bot.summary_tick(NOW + timedelta(hours=12))
    await bot.summary_tick(NOW + timedelta(hours=13))
    assert model.await_count == 3
    assert bot.summary_failures(NOW + timedelta(hours=13)) == 1
    assert "2026-12-23" in log[-1]
    assert "3/3" in log[-1]
    assert "ConnectionError" in log[-1]
    assert "private" not in str(log)
    assert bot.store.counts() == {}
    await bot.summary_tick(NOW + timedelta(days=1))
    assert bot.summary_failures(NOW + timedelta(days=1)) == 0
    assert model.await_count == 3
    await bot.close()


@pytest.mark.asyncio
async def test_upgrade_does_not_backfill_unmarked_or_old_summaries(tmp_path):
    model = AsyncMock(return_value="report")
    bot = scheduled_bot(tmp_path, model)
    bot.store.set(f"summary:2026-12-23:{ORIGIN}:attempts", 2)
    await bot.summary_tick(NOW + timedelta(hours=13))
    await bot.summary_tick(NOW + timedelta(days=1))
    model.assert_not_awaited()
    assert bot.store.counts() == {}
    await bot.close()


@pytest.mark.asyncio
async def test_late_schedule_retries_only_the_original_day_after_midnight(tmp_path):
    model = AsyncMock(side_effect=[ConnectionError(), "report"])
    bot = scheduled_bot(tmp_path, model, hour=23, minute=59)
    await bot.summary_tick(NOW + timedelta(hours=23, minutes=59))
    await bot.summary_tick(NOW + timedelta(days=1))
    assert bot.store.counts() == {"pending": 1}
    assert "2026-12-23" in bot.store.next()[2]
    await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disable", "reopen", "unrelated"])
async def test_consent_is_checked_between_chunks_and_before_merge(tmp_path, change):
    async def model(*_):
        cfg = bot.config["summary"]
        if change == "disable":
            cfg["scheduled"] = False
        elif change == "reopen":
            cfg["_consent_generation"][ORIGIN] += 2
        else:
            cfg["_consent_generation"]["other"] = 1
            bot.config["summary"] = {**cfg, "min_messages": 2}
        return "report"

    llm = AsyncMock(side_effect=model)
    bot = scheduled_bot(
        tmp_path, llm, max_prompt_chars=256, _consent_generation={ORIGIN: 1}
    )
    bot.store.record(ORIGIN, "second", NOW.timestamp() - 1, "member", "x" * 100)
    await bot.summary_tick(NOW)
    assert llm.await_count == (3 if change == "unrelated" else 1)
    assert bot.store.counts() == ({"pending": 1} if change == "unrelated" else {})
    assert bot.store.get(KEY + ":retry") is None
    await bot.close()


@pytest.mark.asyncio
async def test_reopened_subscription_does_not_queue_inflight_result(tmp_path):
    async def model(*_):
        bot.config["summary"]["_consent_generation"] = {ORIGIN: 2}
        return "report"

    llm = AsyncMock(side_effect=model)
    bot = scheduled_bot(tmp_path, llm)
    await bot.summary_tick(NOW)
    await bot.summary_tick(NOW + timedelta(minutes=1))
    await bot.summary_tick(NOW + timedelta(hours=1))
    llm.assert_awaited_once()
    assert bot.store.counts() == {}
    assert not bot.store.get(KEY + ":done")
    assert bot.summary_failures(NOW) == 0
    await bot.close()


@pytest.mark.asyncio
async def test_retry_checks_the_current_subscription_before_queueing(tmp_path):
    async def model(*_):
        bot.config["summary"]["sessions"] = []
        return "report"

    bot = scheduled_bot(tmp_path, model)
    await bot.summary_tick(NOW)
    assert bot.store.counts() == {}
    await bot.close()


@pytest.mark.asyncio
async def test_restart_after_queue_commit_skips_generation(tmp_path):
    bot = scheduled_bot(tmp_path, AsyncMock(side_effect=ConnectionError()))
    await bot.summary_tick(NOW)
    bot.enqueue(f"summary:2026-12-23:{ORIGIN}", ORIGIN, "already accepted")
    await bot.close()

    model = AsyncMock(return_value="second report")
    bot = scheduled_bot(tmp_path, model)
    await bot.summary_tick(NOW)
    model.assert_not_awaited()
    assert bot.summary_failures(NOW) == 0
    assert bot.store.counts() == {"pending": 1}
    await bot.close()
