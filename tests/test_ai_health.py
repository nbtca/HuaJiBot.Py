import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

GROUP = "bot:GroupMessage:private"
NOW = datetime(2026, 12, 31, tzinfo=TZ)
JOB = "summary:2026-12-30:" + GROUP


@pytest_asyncio.fixture
async def bot(tmp_path):
    config = {
        "allowed_sessions": [GROUP],
        "summary": {
            "enabled": True,
            "scheduled": True,
            "sessions": [GROUP],
            "min_messages": 1,
        },
    }
    bot = Runtime(config, None, tmp_path, AsyncMock(), AsyncMock(), print)
    bot.store.record(GROUP, "id", NOW.timestamp() - 60, "name", "private chat")
    try:
        yield bot
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_past_failures_remain_visible_after_daily_alarm_rolls_over(bot):
    bot.summary.llm.side_effect = ConnectionError("secret")
    await bot.summary_tick(NOW)
    assert bot.health.report(NOW.timestamp())["summaries"]["2026-12-30"] == {
        "retrying": 1
    }
    await bot.summary_tick(NOW)
    await bot.summary_tick(NOW + timedelta(hours=13))
    report = bot.health.report((NOW + timedelta(days=1)).timestamp())
    assert "summary_failed" not in report["problems"]
    assert report["summaries"] == {"2026-12-30": {"generation_failed": 1}}
    assert "private" not in json.dumps(report)
    assert "secret" not in json.dumps(report)
    assert not bot.health.report((NOW + timedelta(days=7)).timestamp())["summaries"]


@pytest.mark.asyncio
async def test_summary_delivery_checks_every_part_and_current_authorization(bot):
    bot.summary.llm.return_value = "x" * 2600
    await bot.summary_tick(NOW)
    bot.store.finish(JOB + ":0", "sent")
    assert bot.health.report(NOW.timestamp())["summaries"] == {
        "2026-12-30": {"pending": 1}
    }
    bot.store.retry(JOB + ":1", 3)
    assert bot.health.report(NOW.timestamp())["summaries"] == {
        "2026-12-30": {"delivery_failed": 1}
    }
    bot.config["summary"]["sessions"] = []
    assert bot.health.report(NOW.timestamp())["summaries"] == {}


@pytest.mark.asyncio
async def test_success_after_retry_is_counted_once_and_only_after_delivery(bot):
    bot.summary.llm.side_effect = [TimeoutError(), "report"]
    await bot.summary_tick(NOW)
    await bot.summary_tick(NOW + timedelta(minutes=1))
    bot.store.finish(JOB + ":0", "sent")
    report = bot.health.report((NOW + timedelta(minutes=2)).timestamp())
    assert report["summaries"] == {"2026-12-30": {"sent": 1}}
    assert "summary_failed" not in report["problems"]
