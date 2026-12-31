import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.news import Story
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ
from test_news import GROUP


@pytest.fixture
def bot(tmp_path):
    cfg = normalize({"allowed_sessions": [GROUP]})
    cfg["news"]["sessions"] = [GROUP]
    backup = AsyncMock(return_value=json.dumps(list(reversed(range(16)))))
    runtime = Runtime(
        cfg,
        SimpleNamespace(http=None),
        tmp_path,
        None,
        AsyncMock(),
        print,
        news_fallback=backup,
    )
    yield runtime
    runtime.store.close()


def issue():
    day = str(datetime.now(TZ).date())
    return {day: ([Story("产品", f"工具{i}更新") for i in range(16)], "")}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionError(), TimeoutError(), "", "[2,2]"])
async def test_only_public_candidates_reach_the_second_provider(bot, failure):
    bot.news.llm.side_effect = [failure]
    feed = issue()
    result = await bot.news.compile(feed)
    assert "1. 工具15更新" in next(iter(result.values()))
    assert result == await bot.news.compile(feed)
    bot.news.fallback.assert_awaited_once()
    data = json.loads(bot.news.fallback.await_args.args[1])
    assert set(data[0]) == {"id", "section", "title", "detail"}
    assert GROUP not in str(data)
    assert (
        bot.health.report(datetime.now(TZ).timestamp())["news_ranking"]["status"]
        == "backup"
    )


@pytest.mark.asyncio
async def test_no_switch_for_a_successful_primary(bot):
    bot.news.llm.return_value = json.dumps(list(range(16)))
    await bot.news.compile(issue())
    bot.news.fallback.assert_not_awaited()
    assert bot.store.get("juya:ranking")["status"] == "model"


@pytest.mark.asyncio
async def test_two_invalid_answers_preserve_the_original_headlines(bot):
    bot.news.llm.return_value = ""
    bot.news.fallback.return_value = "invented"
    body = next(iter((await bot.news.compile(issue())).values()))
    assert "1. 工具0更新" in body and "invented" not in body
    assert bot.store.get("juya:ranking")["status"] == "fallback"


@pytest.mark.asyncio
async def test_cancellation_is_not_a_retry_signal(bot):
    bot.news.llm.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await bot.news.compile(issue())
    bot.news.fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_summary_failure_never_uses_news_backup(bot):
    now = datetime.now(TZ)
    bot.config["summary"].update(enabled=True, sessions=[GROUP], min_messages=1)
    bot.store.record(GROUP, "1", now.timestamp(), "tester", "private chat")
    bot.summary.llm.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        await bot.summary.generate(GROUP, now.date())
    bot.news.fallback.assert_not_awaited()
