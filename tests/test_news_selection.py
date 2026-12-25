import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.news_selection import Story, candidates, render, reorder, select
from test_news import DAY, GROUP, NOW, XML, expire, make


def sample(n):
    return [Story(f"栏目{i % 5}", f"工具{i}更新") for i in range(n)]


@pytest.mark.parametrize(
    "n,want", [(1, 1), (8, 8), (9, 8), (15, 8), (16, 10), (30, 10), (31, 12), (100, 12)]
)
def test_sizes(n, want):
    rows = sample(n)
    output = render(DAY, (rows, ""), rows)
    assert f"精选 {want} 条" in output
    assert len(output) <= 1500


def test_variety_and_priority():
    rows = [Story("开发", "Codex 升级 " + str(i)) for i in range(10)]
    rows += sample(12) + [Story("开发", "Codex 严重漏洞"), Story("营销", "有奖转发")]
    picked = select(rows, len(rows))
    assert len(picked) == 10 and picked[0].major
    assert sum(x.vendor == "openai" for x in picked) == 3
    assert rows[-1] not in picked
    assert Story("产品", "API 降价").score > Story("产品", "公司融资").score
    assert (
        Story("产品", "产品升级", "https://openai.com/blog").score
        > Story("产品", "产品升级", "https://openai.com.fake.example").score
    )
    assert (
        len(select([Story("模型发布", f"模型{i}正式发布") for i in range(13)], 13))
        == 13
    )


def test_recent_updates():
    old = Story("要闻", "GPT 5 内测")
    new = Story("要闻", "GPT 5 正式发布", "https://openai.com/blog")
    rows = [old, new, new, Story("产品", "GPT 5 发布", new.url)]
    assert candidates(DAY, {DAY: (rows, ""), "2026-12-17": ([old], "")}) == [new]
    assert old in candidates(DAY, {DAY: (rows, ""), "2026-12-16": ([old], "")})


@pytest.mark.parametrize(
    "answer", ["[]", "[false,1]", "[0,2]", "[1,1]", '{"title":"伪造"}', "invalid"]
)
def test_invalid_rank(answer):
    with pytest.raises(ValueError):
        reorder(sample(2), answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("n,failure", [(15, False), (20, False), (20, True)])
async def test_daily_rank(tmp_path, monkeypatch, n, failure):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    r = make(tmp_path)

    async def rank(origin, data, prompt):
        assert origin == GROUP
        return (
            "伪造"
            if failure
            else json.dumps(list(reversed(range(len(json.loads(data))))))
        )

    mock = AsyncMock(side_effect=rank)
    r.news.llm = mock
    r.news.sessions.add(GROUP)
    html = "".join(
        f"<h3>{s.section}</h3><ul><li>{s.title}</li></ul>" for s in sample(n)
    )
    r.services.http.data = XML.replace(
        XML.split("概览</h2>".encode())[1].split(b"<h2>")[0], html.encode()
    )
    first, second = await asyncio.gather(r.news.command(""), r.news.command(""))
    assert first == second and "伪造" not in first
    assert ("1. 工具19更新" if n > 15 and not failure else "1. 工具0更新") in first
    await r.news.tick(NOW)
    assert r.store.next()[2] == first
    assert mock.await_count == int(n > 15)
    r.store.close()
    r = make(tmp_path)
    r.news.llm = mock
    r.news.sessions.add(GROUP)
    expire(r)
    assert await r.news.command("") == first
    assert mock.await_count == int(n > 15)
    r.store.close()
