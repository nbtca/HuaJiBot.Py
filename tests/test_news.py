import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.news import CACHE, FEED, parse_feed
from huaji_port.huaji.routing import parse_command
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

GROUP = "qq:GroupMessage:1"
DAY = "2026-12-20"
NOW = datetime(2026, 12, 20, 8, tzinfo=TZ)
XML = f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<item><title>{DAY}</title><link>https://daily.juya.uk/issues/{DAY}/</link>
<description>截断…</description><content:encoded><![CDATA[
<h2>概览</h2><h3>要闻</h3><ul><li>模型<strong>更新</strong> <a href="https://example.org">↗</a> <code>#1</code></li></ul>
<h2>详细</h2><li>不重复</li>]]></content:encoded></item>
<item><title>2026-12-19</title><link>https://daily.juya.uk/issues/2026-12-19/</link><description>昨天</description></item>
</channel></rss>""".encode()


class Http:
    status = 200
    headers = {"ETag": "test"}
    calls = 0
    data = XML

    def get(self, url, **kw):
        assert url == FEED and not kw["allow_redirects"]
        self.calls += 1
        self.request = kw["headers"]
        self.content = self
        return self

    async def iter_chunked(self, size):
        yield self.data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


def make(path):
    cfg = normalize({"allowed_sessions": [GROUP]})
    return Runtime(
        cfg,
        SimpleNamespace(http=Http()),
        path,
        AsyncMock(return_value=True),
        None,
        lambda _: None,
    )


def expire(r):
    r.store.set(CACHE, {**r.store.get(CACHE), "next": 0})


def test_feed():
    from huaji_port.huaji.news_selection import render

    issues = {d: render(d, f, f[0]) for d, f in parse_feed(XML).items()}
    assert "【要闻】\n1. 模型更新\n" in issues[DAY]
    assert all(x not in issues[DAY] for x in ["截断", "重复", "↗", "#1"])
    assert "昨天" in issues["2026-12-19"]
    for data in (
        b"<rss/>",
        XML.replace(b"daily.juya.uk", b"fake.example"),
        b"<!DOCTYPE rss><rss/>",
    ):
        with pytest.raises(ValueError):
            parse_feed(data)
    assert parse_command("/早报") == ("news", "")
    assert parse_command("/资讯 早报") == ("news", "早报")
    assert parse_command("/ai 早报") == ("ai", "早报")


@pytest.mark.asyncio
async def test_manual(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    r = make(tmp_path)
    await r.news.tick(NOW)
    for cmd in ("订阅 08:00", "取消订阅", "状态", "历史 " + DAY):
        assert await r.news.command(cmd) == "用法：/早报"
    assert r.services.http.calls == 0
    responses = await asyncio.gather(*(r.news.command("") for _ in range(5)))
    assert all("模型更新" in x for x in responses)
    assert r.services.http.calls == 1
    expire(r)
    r.services.http.status = 304
    assert "模型更新" in await r.news.command("早报")
    assert r.services.http.request == {"If-None-Match": "test"}
    expire(r)
    r.services.http.status = 429
    assert "缓存" in await r.news.command("")
    assert not r.store.next()
    r.store.close()


@pytest.mark.asyncio
async def test_publish_before_eight_and_restart(tmp_path):
    r = make(tmp_path)
    r.news.sessions.add(GROUP)
    early = NOW - timedelta(hours=2)
    r.services.http.data = XML.replace(DAY.encode(), b"2026-12-18")
    await r.news.tick(early)
    assert not r.store.next()
    expire(r)
    r.services.http.data = XML
    await r.news.tick(early + timedelta(minutes=5))
    assert "模型更新" in r.store.next()[2]
    await r.delivery_once()
    r.send.assert_awaited_once()
    r.store.close()
    r = make(tmp_path)
    r.news.sessions.add(GROUP)
    await r.news.tick(NOW)
    assert not r.store.next() and r.services.http.calls == 0
    r.store.close()


@pytest.mark.asyncio
async def test_existing_recipient(tmp_path):
    r = make(tmp_path)
    r.store.set("juya:at:" + GROUP, "22:00")
    await r.news.tick(NOW)
    assert r.store.next()
    r.store.close()
