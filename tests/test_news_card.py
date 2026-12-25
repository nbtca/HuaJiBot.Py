import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from huaji_port.huaji.card_assets import CardFont
from huaji_port.huaji.news_card import COLUMN, _wrap, render_news
from huaji_port.huaji.news_selection import Story, render
from PIL import Image
from test_news import DAY, GROUP, NOW, make

LINK = f"https://daily.juya.uk/issues/{DAY}/"


def test_render_long_edition(tmp_path):
    rows = [
        Story(
            f"技术与洞察{i % 4}",
            f"开发团队第 {i} 份报告，涉及多种模型与开发工具的评测和研究。",
        )
        for i in range(12)
    ]
    body = render(DAY, (rows, ""), rows)
    path = render_news(tmp_path, DAY, body)
    with Image.open(path) as card:
        assert card.format == "PNG" and card.width == 1080 and 1800 < card.height < 4500
        assert card.getpixel((0, 0)) == (255, 251, 243)
        assert card.getpixel((65, 400)) == (206, 66, 29)
    assert render_news(tmp_path, DAY, body) == path
    assert render_news(tmp_path, DAY, render(DAY, ([], "仅有摘要"), [])) is None
    assert render_news(tmp_path, DAY, body.replace("精选 8 条", "精选 7 条")) is None
    f = CardFont(41)
    lines = _wrap("混合 English 文本" + "A" * 120 + "测试", f)
    assert all(f.getlength(x) <= COLUMN for x in lines)
    assert "".join(lines).replace(" ", "") == "混合English文本" + "A" * 120 + "测试"


@pytest.mark.asyncio
async def test_shared_card_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime", SimpleNamespace(now=lambda zone: NOW)
    )
    r = make(tmp_path)
    r.news.sessions.add(GROUP)
    r.send_media = AsyncMock(return_value=True)
    reply = AsyncMock(return_value=None)
    command, _ = await asyncio.gather(r.news.command("", reply), r.news.tick(NOW))
    assert command is None
    path, caption = reply.await_args.args
    assert Path(path).is_file() and caption == LINK
    assert r.services.http.calls == 1
    r.store.close()
    r = make(tmp_path)
    r.news.sessions.add(GROUP)
    r.send_media = AsyncMock(return_value=True)
    await r.news.tick(NOW)
    assert await r.delivery_once()
    r.send_media.assert_awaited_once_with(GROUP, LINK, path)
    r.send.assert_not_awaited()
    assert not r.store.next()
    r.store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "upload", "render"])
async def test_card_fallback(tmp_path, monkeypatch, failure):
    r = make(tmp_path)
    r.news.sessions.add(GROUP)
    r.send_media = AsyncMock(side_effect=ConnectionError())
    if failure == "render":

        def fail(*args):
            raise OSError()

        monkeypatch.setattr("huaji_port.huaji.news.render_news", fail)
    await r.news.tick(NOW)
    if failure == "missing":
        next(r.card_directory.glob("juya-*.png")).unlink()
    assert await r.delivery_once()
    r.send.assert_awaited_once()
    body = r.send.await_args.args[1]
    assert "模型更新" in body and LINK in body
    assert r.send_media.await_count == int(failure == "upload")
    r.store.close()


@pytest.mark.asyncio
async def test_manual_cached_caption(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "huaji_port.huaji.news.datetime",
        SimpleNamespace(now=lambda zone: NOW.replace(day=21)),
    )
    r = make(tmp_path)
    reply = AsyncMock(side_effect=ConnectionError())
    text = await r.news.command("", reply)
    assert "最近一期" in reply.await_args.args[1]
    assert "模型更新" in text and "最近一期" in text
    assert not r.store.next()
    r.store.close()
