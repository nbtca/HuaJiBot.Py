import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.news import CACHE, parse_feed
from huaji_port.huaji.news_card import render_news
from huaji_port.huaji.news_selection import Story, render
from PIL import Image
from test_news import DAY, GROUP, NOW, XML, expire, make


def edition(overview, details=""):
    return XML.replace(
        XML.split("概览</h2>".encode())[1].split(b"]]></content:encoded>")[0],
        f"<h3>开发工具</h3><ul>{overview}</ul><h2>详情</h2>{details}".encode(),
    )


def test_linked_headline_keeps_impact_and_original_reference(tmp_path):
    feed = parse_feed(
        edition(
            '<li><a href="https://example.org/a">编译工具更新</a> <code>#7</code></li>',
            '<h3><a href="https://example.org/a">编译工具更新</a></h3>'
            "<blockquote>编译工具更新。自 1 月起，免费用户每日可构建 30 次。</blockquote>",
        )
    )[DAY]
    body = render(DAY, feed, feed[0])
    assert "1. 编译工具更新" in body
    assert "自 1 月起，免费用户每日可构建 30 次。" in body
    assert "原刊第 7 条" in body and "example.org" in body
    assert render_news(tmp_path, DAY, body)


def test_full_digest_fits_one_message_and_one_card(tmp_path):
    stories = [
        Story(
            f"技术与洞察{i % 6}",
            f"开发团队第 {i} 份报告，涉及多种模型与开发工具的评测和研究。",
            f"https://example.org/{i}",
            "新版本调整了编译策略。即日起，所有开发者都能使用新的调试功能，旧项目需要先升级依赖才能启用。",
        )
        for i in range(32)
    ]
    body = render(DAY, (stories, ""), stories)
    assert len(body) <= 1500
    assert body.count("即日起") == body.count("example.org") == 12
    with Image.open(render_news(tmp_path, DAY, body)) as image:
        assert image.width == 1080 and image.height < 4500


@pytest.mark.parametrize("count, expected", [(9, 8), (20, 10), (35, 12)])
def test_single_section_fills_remaining_slots(count, expected):
    rows = [Story("工具", f"工具{i}发布") for i in range(count)]
    assert f"精选 {expected} 条" in render(DAY, (rows, ""), rows)


def test_exhausted_vendor_mix_does_not_hide_independent_updates():
    rows = [Story("工具", f"Codex 服务区 {i} 调整配额") for i in range(16)]
    assert "精选 10 条" in render(DAY, (rows, ""), rows)


def test_excerpt_favors_new_conditions_over_a_repeated_headline():
    story = Story(
        "工具",
        "客户端额度调整",
        detail="开发团队今日发布客户端额度调整。旧版从下个月起不再支持同步。",
    )
    body = render(DAY, ([story], ""), [story])
    assert "旧版从下个月起不再支持同步。" in body
    assert "开发团队今日发布客户端额度调整" not in body


def test_short_edition_excludes_advertising():
    stories = [Story("工具", "插件更新"), Story("福利", "抽奖送会员")]
    text = render(DAY, (stories, ""), stories)
    assert "插件更新" in text and "抽奖" not in text


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    runtime = make(tmp_path)
    runtime.news.sessions.add(GROUP)
    yield runtime
    runtime.store.close()


@pytest.mark.asyncio
async def test_updated_feed_improves_manual_copy_without_another_push(bot):
    bot.services.http.data = edition("<li>首次发布</li>")
    await bot.news.tick(NOW)
    assert "首次发布" in bot.store.next()[2]
    expire(bot)
    bot.services.http.data = edition("<li>首次发布</li><li>兼容性更新</li>")
    assert "兼容性更新" in await bot.news.command("")
    await bot.news.tick(NOW)
    assert bot.store.counts() == {"pending": 1}
    assert "兼容性更新" not in bot.store.next()[2]


@pytest.mark.asyncio
async def test_description_only_does_not_consume_daily_push(bot):
    bot.services.http.data = edition("")
    await bot.news.tick(NOW)
    assert bot.store.next() is None
    expire(bot)
    bot.services.http.data = XML
    await bot.news.tick(NOW)
    assert "模型更新" in bot.store.next()[2]


@pytest.mark.asyncio
async def test_legacy_cache_survives_partial_refresh_and_accepts_details(bot):
    old = [Story("开发工具", "工具更新")]
    previous = render(DAY, (old, ""), old)
    bot.store.set("juya:editions", {DAY: previous})
    assert (await bot.news.compile({DAY: ([], "摘要")}))[DAY] == previous
    current = [Story("开发工具", "工具更新", detail="用户可在设置里开启。")]
    assert "用户可在设置里开启" in (await bot.news.compile({DAY: (current, "")}))[DAY]


@pytest.mark.asyncio
async def test_first_refresh_upgrades_legacy_digest_even_when_feed_is_unchanged(bot):
    bot.store.set(CACHE, {"etag": "test", "issues": {DAY: "旧版标题"}})
    assert "原刊第 1 条" in await bot.news.command("")
    assert bot.services.http.request == {}


@pytest.mark.asyncio
async def test_prior_feed_does_not_hide_unpublished_headlines(bot):
    old = [Story("产品", f"产品{i}更新") for i in range(10)]
    yesterday = "2026-12-19"
    await bot.news.compile({yesterday: (old, "")})
    today = await bot.news.compile({yesterday: (old, ""), DAY: (old, "")})
    assert "产品9更新" in today[DAY]
    assert "产品0更新" not in today[DAY]


@pytest.mark.asyncio
async def test_ranking_can_surface_actionable_news_amid_releases(bot):
    stories = [Story("模型发布", f"模型{i}正式发布") for i in range(15)]
    stories.append(Story("开发工具", "旧客户端需在本周升级"))
    bot.news.llm = AsyncMock(return_value=json.dumps(list(reversed(range(16)))))
    body = (await bot.news.compile({DAY: (stories, "")}))[DAY]
    assert "1. 旧客户端需在本周升级" in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count, response, expected",
    [
        (15, "[]", "rules"),
        (16, "[]", "fallback"),
        (16, TimeoutError(), "fallback"),
        (16, json.dumps(list(range(16))), "model"),
    ],
)
async def test_status_tracks_cached_selection_not_attempts(
    bot, count, response, expected
):
    stories = [Story("开发工具", f"软件{i}更新") for i in range(count)]
    bot.news.llm = AsyncMock(side_effect=[response])
    feed = {DAY: (stories, "")}
    first = await bot.news.compile(feed)
    assert "精选" in first[DAY]
    assert bot.store.get("juya:ranking") == {"day": DAY, "status": expected}
    assert await bot.news.compile(feed) == first
    assert bot.store.get("juya:ranking") == {"day": DAY, "status": expected}
