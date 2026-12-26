"""Offline checks for work sharing, bounded rendering and event loop responsiveness."""

import asyncio
import hashlib
import io
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from huaji_port.huaji import card_assets, github_bridge
from huaji_port.huaji.card_assets import CardAssets, CardFont
from huaji_port.huaji.github_bridge import (
    GitHubPost,
    GitHubPresentation,
    fit,
    wrap_text,
)
from PIL import Image


def png(color="red", size=(72, 72)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return output.getvalue()


def record_threads(monkeypatch, target, name):
    original = getattr(target, name)
    threads = []

    def record(*args, **kwargs):
        threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, record)
    return threads


def test_wrap_stops_measuring_after_visible_lines_and_preserves_emoji():
    font = CardFont(26)
    font.width = Mock(return_value=1)
    text = "👩‍⚕️👍🏽🇨🇳\n\n:smile:🎉" + "a" * 11000
    assert wrap_text(text, font, 3, 3) == ["👩‍⚕️👍🏽🇨🇳", "", "😄🎉…"]
    assert font.width.call_count < 30
    font.width.reset_mock()
    assert fit("👩‍⚕️中" + "x" * 11000, font, 3) == "👩‍⚕️中…"
    assert font.width.call_count < 20
    assert wrap_text("a\n\nb", font, 1, 3) == ["a", "", "b"]
    assert wrap_text("❤️\u200dx", font, 1, 3) == ["❤️", "\u200d", "x"]


def test_fractional_emoji_widths_still_fit_exactly():
    font = CardFont(32)
    text = "👍🏽" * 20
    width = font.getlength(text)
    assert fit(text, font, width) == text
    assert wrap_text(text, font, width, 2) == [text]


def test_repeated_emoji_reuses_tile_and_offline_label(monkeypatch):
    card_assets._emoji_tile.cache_clear()
    font = CardFont(26, assets={"🎉": png("#123456")})
    target = Image.new("RGB", (300, 80))
    opened = record_threads(monkeypatch, Image, "open")
    labels = record_threads(monkeypatch, card_assets.emoji, "demojize")
    for y in (0, 36):
        font.draw(target, (0, y), "🎉🎉👩‍⚕️👩‍⚕️", "white")
    assert len(opened) == len(labels) == 1
    assert target.getpixel((10, 20)) == target.getpixel((38, 56)) == (18, 52, 86)


@pytest.mark.asyncio
async def test_card_layout_once_off_loop_while_shortener_is_blocked(
    tmp_path, monkeypatch
):
    started, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def post(*args, **kwargs):
        started.set()
        await release.wait()
        yield SimpleNamespace(status=400)

    config = {"short_link": {"enabled": True, "api": "https://example.invalid/"}}
    presentation = GitHubPresentation(
        SimpleNamespace(post=post), config, tmp_path, print
    )
    event = GitHubPost("issues", "org/repo", "Title", ("text",), "actor", "url")
    layout = record_threads(monkeypatch, github_bridge, "card_rows")
    fonts = record_threads(monkeypatch, github_bridge, "card_fonts")
    checks = record_threads(monkeypatch, Path, "exists")
    renders = record_threads(monkeypatch, Image.Image, "save")
    slow = asyncio.create_task(presentation.shorten(event.url))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            first, second = await asyncio.gather(
                presentation.card(event), presentation.card(event)
            )
        assert first and first == second
        assert not slow.done()
        assert len(layout) == len(renders) == 1 and len(fonts) == 1
        assert checks and threading.get_ident() not in layout + fonts + checks + renders
    finally:
        release.set()
        await slow
    assert await presentation.card(event) == first
    assert len(renders) == 1


@pytest.mark.asyncio
async def test_emoji_prefetch_uses_wrapped_rows_and_clipped_commit_subjects(tmp_path):
    view = GitHubPresentation(None, {}, tmp_path, print)
    view.assets.emojis = AsyncMock(return_value={})
    issue = GitHubPost(
        "issues",
        "org/repo",
        "Title",
        ("- [x] :tada:" + "\n正文" * 14 + "🔥",),
        "@user",
        "",
        number="#12",
        heading="标题 👩‍⚕️",
    )
    push = GitHubPost(
        "push",
        "org/repo",
        "Title",
        ("text fallback 🔥",),
        "@user",
        "",
        commits=(("abcdef1", "👍🏽" + "x" * 200 + "🔥"),),
    )
    assert await view.card(issue)
    visible = view.assets.emojis.await_args.args[0]
    assert "标题 👩‍⚕️" in visible and "☑ 🎉" in visible and "🔥" not in visible
    assert await view.card(push)
    visible = view.assets.emojis.await_args.args[0]
    assert "👍🏽" in visible and "🔥" not in visible


@pytest.mark.asyncio
async def test_reused_card_survives_pruning_before_it_is_queued(tmp_path):
    view = GitHubPresentation(None, {}, tmp_path, print)
    event = GitHubPost("issues", "org/repo", "Title", ("text",), "actor", "url")
    cached = Path(await view.card(event))
    orphan = tmp_path / "orphan.png"
    orphan.write_bytes(b"old")
    for path in (cached, orphan):
        os.utime(path, (time.time() - 8 * 86400,) * 2)
    # Simulate a cache hit while the shortener is still working. The database
    # does not reference this card until the complete notification is ready.
    assert await view.card(event) == str(cached)
    await asyncio.to_thread(view.prune, set())
    assert cached.is_file() and not orphan.exists()


@pytest.mark.asyncio
async def test_short_links_share_one_request_per_url_and_bound_parallelism(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    active = peak = 0

    @asynccontextmanager
    async def post(api, **kwargs):
        nonlocal active, peak
        url = kwargs["json"]["url"]
        calls.append(url)
        active += 1
        peak = max(peak, active)
        if active == 4:
            started.set()

        async def chunks(size):
            yield json.dumps({"url": url + "/short"}).encode()

        try:
            await release.wait()
            yield SimpleNamespace(
                status=200, content=SimpleNamespace(iter_chunked=chunks)
            )
        finally:
            active -= 1

    config = {"short_link": {"enabled": True, "api": "https://links.invalid/"}}
    view = GitHubPresentation(SimpleNamespace(post=post), config, tmp_path, print)
    urls = [f"https://test.invalid/{i}" for i in range(8)] * 3
    requests = asyncio.gather(*(view.shorten(url) for url in urls))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert len(calls) == 4
    finally:
        release.set()
        result = await requests
    assert result == [url + "/short" for url in urls]
    assert await view.shorten(urls[0]) == result[0]
    assert peak == 4 and active == 0 and len(calls) == len(set(urls))


@pytest.mark.asyncio
async def test_short_link_retry_is_shared_and_cache_evicts_only_oldest(tmp_path):
    config = {"short_link": {"enabled": True, "api": "https://links.invalid/"}}
    view = GitHubPresentation(None, config, tmp_path, print)
    for i in range(256):
        view.cache[str(i)] = f"https://links.invalid/{i}"
    assert await view.shorten("0") == "https://links.invalid/0"
    link = "https://links.invalid/new"
    view._request_short_link = AsyncMock(side_effect=[TimeoutError(), link])
    assert await asyncio.gather(view.shorten("new"), view.shorten("new")) == [
        link,
        link,
    ]
    assert view._request_short_link.await_count == 2
    assert len(view.cache) == 256 and "0" in view.cache and "1" not in view.cache


@pytest.mark.asyncio
async def test_asset_cache_and_png_processing_run_off_loop(tmp_path, monkeypatch):
    raw = png()

    async def chunks(size):
        yield raw

    @asynccontextmanager
    async def get(url, *, allow_redirects):
        assert not allow_redirects
        yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

    http = SimpleNamespace(get=Mock(side_effect=get))
    assets = CardAssets(http, tmp_path, print)
    decode = record_threads(monkeypatch, card_assets, "image_bytes")
    reads = record_threads(monkeypatch, Path, "read_bytes")
    writes = record_threads(monkeypatch, Path, "replace")
    args = ("test", ["local"], 65536, 72)
    result = await assets.get(*args)
    assert result and await assets.get(*args) == await assets.get(*args) == result
    assert http.get.call_count == 1
    assert len(decode) <= 2 and len(reads) == len(writes) == 1
    assert threading.get_ident() not in decode + reads + writes
    next(tmp_path.glob("*.png")).write_bytes(b"corrupt")
    assert await assets.get(*args) == result
    assert http.get.call_count == 2


@pytest.mark.asyncio
async def test_cached_asset_bypasses_busy_downloads_and_card_cancellation_drains(
    tmp_path,
):
    busy, release = asyncio.Event(), asyncio.Event()
    active = 0

    @asynccontextmanager
    async def get(url, *, allow_redirects):
        nonlocal active
        active += 1
        if active == 6:
            busy.set()
        try:
            await release.wait()
            yield SimpleNamespace(status=503)
        finally:
            active -= 1

    presentation = GitHubPresentation(
        SimpleNamespace(get=get), {}, tmp_path / "cards", print
    )
    assets = presentation.assets
    assets.directory.mkdir()
    cached = assets.directory / (hashlib.sha256(b"cached").hexdigest() + ".png")
    cached.write_bytes(png())
    post = GitHubPost(
        "issues", "org/repo", "Title", ("😀😁😂😃😄😅😆",), "actor", "url"
    )
    task = asyncio.create_task(presentation.card(post))
    try:
        async with asyncio.timeout(3):
            await busy.wait()
            assert await assets.get("cached", [], 65536, 72)
            assert active == 6
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
    assert active == 0 and not assets.pending and not presentation._cards


@pytest.mark.asyncio
async def test_cancelling_one_waiter_keeps_asset_but_last_waiter_drains_it(tmp_path):
    assets = CardAssets(None, tmp_path, print)
    started, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def load(*args):
        started.set()
        try:
            await release.wait()
            return b"asset"
        finally:
            stopped.set()

    assets.load = AsyncMock(side_effect=load)
    args = ("asset", [], 65536, 72)
    first = asyncio.create_task(assets.get(*args))
    second = asyncio.create_task(assets.get(*args))
    await asyncio.wait_for(started.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not stopped.is_set()
    asyncio.get_running_loop().call_soon(release.set)
    assert await assets.get(*args) == await second == b"asset"
    assert assets.load.await_count == 1 and not assets.pending

    for gate in (started, release, stopped):
        gate.clear()
    single = asyncio.create_task(assets.get(*args))
    await asyncio.wait_for(started.wait(), 3)
    single.cancel()
    with pytest.raises(asyncio.CancelledError):
        await single
    assert stopped.is_set() and not assets.pending


@pytest.mark.asyncio
async def test_emoji_workers_bound_fanout_and_merge_variation_selectors(tmp_path):
    assets = CardAssets(None, tmp_path, print)
    active = peak = 0
    keys = []

    async def get(key, urls, limit, size):
        nonlocal active, peak
        keys.append(key)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if key.endswith("1f600"):
            raise OSError
        return b"asset"

    assets.get = get
    values = "".join(chr(0x1F600 + i) for i in range(32))
    images = await assets.emojis("❤️❤" + values * 2)
    assert set(images) == {"❤️", "❤", *values[1:]}
    assert 1 < peak <= 6 and len(keys) == len(set(keys)) == 33
