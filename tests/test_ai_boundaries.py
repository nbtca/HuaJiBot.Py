import json
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.news_selection import Story
from test_ai_observer import GROUP
from test_ai_observer import main as main
from test_ai_observer import plugin as plugin
from test_news import make


@pytest.mark.asyncio
async def test_model_error_logs_exclude_question_and_provider_body(plugin, main):
    error = ConnectionError("secret connection parameters")
    error.status_code = 503
    plugin.context.llm_generate.side_effect = error
    with pytest.raises(ConnectionError):
        await plugin._generate(GROUP, "private question", "private rules")
    plugin.context.llm_generate.assert_awaited_once()
    call = plugin.context.llm_generate.await_args.kwargs
    assert call["contexts"] == [] and call["tools"] is None
    logged = str(main.logger.warning.call_args)
    assert "503" in logged and "ConnectionError" in logged
    assert "private" not in logged and "secret" not in logged and GROUP not in logged


def test_upgrades_only_the_previous_default():
    previous = "你是 NBTCA 社团助手。请用简洁中文回答，不要声称执行了未实际执行的操作。"
    assert "引用" in normalize({"ai_system_prompt": previous})["ai_system_prompt"]
    assert normalize({"ai_system_prompt": "Custom"})["ai_system_prompt"] == "Custom"


@pytest.mark.asyncio
async def test_deadline_late_in_an_article_reaches_the_ranking_model(tmp_path):
    rt = make(tmp_path)
    try:
        story = Story(
            "开发",
            "客户端变更",
            detail="开发团队介绍了新版的使用方法。" * 10
            + "旧版本将在周五停用，请提前迁移。",
        )
        rt.news.llm = AsyncMock(return_value="[0]")
        await rt.news._rank(GROUP, [story])
        payload = json.loads(rt.news.llm.await_args.args[1])
        assert "周五停用" in payload[0]["detail"]
        assert story.excerpt(50) == "旧版本将在周五停用，请提前迁移。"
    finally:
        await rt.close()
