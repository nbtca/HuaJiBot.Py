from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

GROUP = "qq:GroupMessage:scheduled"
BEFORE = datetime(2026, 12, 30, 23, 56, tzinfo=TZ)
AFTER = BEFORE + timedelta(hours=3)


def runtime(path, llm):
    cfg = {
        "allowed_sessions": [GROUP],
        "summary": {
            "enabled": True,
            "scheduled": True,
            "sessions": [GROUP],
            "min_messages": 1,
        },
    }
    return Runtime(cfg, None, path, None, llm, print)


@pytest.mark.asyncio
async def test_restart_recovers_a_planned_report_after_the_scheduled_hour(tmp_path):
    llm = AsyncMock(return_value="daily report")
    bot = runtime(tmp_path, llm)
    bot.store.record(GROUP, "msg", BEFORE.timestamp(), "A", "meeting at noon")
    await bot.summary_tick(BEFORE)
    await bot.close()
    llm.assert_not_awaited()
    bot = runtime(tmp_path, llm)
    try:
        await bot.summary_tick(AFTER)
        await bot.summary_tick(AFTER + timedelta(minutes=1))
        llm.assert_awaited_once()
        assert bot.store.counts() == {"pending": 1}
        assert "2026-12-30" in bot.store.next()[2]
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["revoked", "missed_day", "unmarked", "changed_time"])
async def test_expired_and_unapproved_jobs_do_not_trigger_backfill(tmp_path, case):
    llm = AsyncMock(return_value="daily report")
    bot = runtime(tmp_path, llm)
    try:
        bot.store.record(GROUP, "msg", BEFORE.timestamp(), "A", "meeting at noon")
        if case != "unmarked":
            await bot.summary_tick(BEFORE)
        if case == "revoked":
            with bot.store.revoke_summaries([GROUP]):
                pass
        if case == "changed_time":
            bot.config["summary"]["minute"] = 10
        now = AFTER + timedelta(days=1) if case == "missed_day" else AFTER
        await bot.summary_tick(now)
        llm.assert_not_awaited()
        assert not bot.store.counts()
    finally:
        await bot.close()
