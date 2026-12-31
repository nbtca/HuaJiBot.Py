import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from huaji_port.huaji import document_source
from huaji_port.huaji.document_source import DocumentSource
from huaji_port.huaji.runtime import Runtime

pytestmark = pytest.mark.asyncio

REPAIR = {
    "path": "repair/repair-day.md",
    "sha": "42f5821bbbd8179f2dc72c6cab58b63828586fa2",
    "content": "# 维修日\n",
}
JOIN = {
    "path": "about/join.md",
    "sha": "954c46ae82de37b569665f66ed6900593982f3b4",
    "content": "# 招新\n",
}


@asynccontextmanager
async def response(files=None, *, status=200, etag=None, raw=None):
    async def chunks(size):
        data = raw if raw is not None else json.dumps({"files": files}).encode()
        for start in range(0, len(data), size):
            yield data[start : start + size]

    yield SimpleNamespace(
        status=status,
        headers={"ETag": etag} if etag else {},
        content=SimpleNamespace(iter_chunked=chunks),
    )


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr(document_source, "monotonic", now)
    return now


async def test_concurrent_callers_share_one_public_download(clock):
    http = Mock()
    http.get.side_effect = [response([REPAIR, JOIN], etag='W/"first"')]
    source = DocumentSource(http, pytest.fail)
    first, second = await asyncio.gather(source.load(), source.load())
    assert first == [REPAIR, JOIN]
    assert second is first
    clock.return_value = 899
    assert await source.load() is first
    http.get.assert_called_once()
    args, options = http.get.call_args
    assert args == ("https://docs.nbtca.space/docs-api/bundle.json",)
    assert options["headers"] == {}
    assert options["allow_redirects"] is False
    assert 0 < options["timeout"] <= 15


async def test_revalidation_keeps_identity_until_the_published_pages_change(clock):
    http = Mock()
    http.get.side_effect = [
        response([REPAIR], etag='W/"first"'),
        response(status=304),
        response([REPAIR]),
        response([JOIN]),
    ]
    source = DocumentSource(http, pytest.fail)
    original = await source.load()
    clock.return_value = 900
    assert await source.load() is original
    assert http.get.call_args.kwargs["headers"] == {"If-None-Match": 'W/"first"'}
    clock.return_value = 1800
    assert await source.load() is original
    clock.return_value = 2700
    assert await source.load() == [JOIN]
    assert http.get.call_args.kwargs["headers"] == {}
    assert original == [REPAIR]


async def test_bad_snapshot_keeps_the_last_good_pages_and_etag_until_recovery(clock):
    http, log = Mock(), Mock()
    http.get.side_effect = [
        response([REPAIR], etag='"good"'),
        response([JOIN, dict(REPAIR, content="changed")], etag='"bad"'),
        response(status=304),
    ]
    source = DocumentSource(http, log)
    original = await source.load()
    clock.return_value = 900
    assert await source.load() is original
    assert source.stale
    clock.return_value = 959
    assert await source.load() is original
    assert http.get.call_count == 2
    log.assert_called_once()
    clock.return_value = 960
    assert await source.load() is original
    assert http.get.call_args.kwargs["headers"] == {"If-None-Match": '"good"'}
    assert not source.stale


@pytest.mark.parametrize(
    "failure",
    [
        response([]),
        response([None]),
        response([REPAIR, REPAIR]),
        response([dict(REPAIR, path="about/../join.md")]),
        response([dict(REPAIR, path="/absolute.md")]),
        response([dict(REPAIR, path="about/join.md?redirect=.md")]),
        response([dict(REPAIR, path="script.js")]),
        response([dict(REPAIR, content=42)]),
        response([dict(REPAIR, sha="0" * 40)]),
        response(raw=b"<html>"),
        response(raw=json.dumps({"files": [JOIN]}).encode() + b" " * 4_000_000),
        response([JOIN], status=302),
        response(status=304),
        response([JOIN], status=503),
        TimeoutError("private"),
        aiohttp.ClientPayloadError("private"),
    ],
)
async def test_first_failure_has_no_snapshot_and_backs_off(failure, clock):
    http, log = Mock(), Mock()
    http.get.side_effect = [failure, response([JOIN])]
    source = DocumentSource(http, log)
    assert await source.load() == []
    assert not source.stale
    assert await source.load() == []
    log.assert_called_once()
    assert "private" not in str(log.call_args)
    clock.return_value = 60
    assert await source.load() == [JOIN]


async def test_no_http_means_no_documents():
    assert await DocumentSource(None, pytest.fail).load() == []


async def test_scheduler_tracks_publication_without_waiting_for_a_question(
    tmp_path, clock
):
    http = Mock()
    http.get.side_effect = [
        response([REPAIR], etag='"before"'),
        response(status=304),
        response([JOIN], etag='"after"'),
    ]
    cfg = {"allowed_sessions": ["qq:GroupMessage:club"], "news": {"enabled": False}}
    model, send = AsyncMock(), AsyncMock()
    rt = Runtime(cfg, SimpleNamespace(http=http), tmp_path, send, model, Mock())
    try:
        now = datetime.now(timezone.utc)
        await rt.tick(now)
        pages, _ = await rt.documents.lookup("维修日")
        assert pages[0].path == REPAIR["path"]
        clock.return_value = 60
        await rt.tick(now + timedelta(minutes=1))
        assert http.get.call_args.kwargs["headers"] == {"If-None-Match": '"before"'}
        clock.return_value = 120
        await rt.tick(now + timedelta(minutes=2))
        assert http.get.call_count == 3
        pages, _ = await rt.documents.lookup("维修日")
        assert not pages
        updated, _ = await rt.documents.lookup("协会招新")
        assert updated[0].path == JOIN["path"]
        state = rt.health.report(now.timestamp())["upstreams"]["documents"]
        assert state["files"] == 1 and state["last_success"] is not None
        assert state["last_failure"] is None
        cfg["ai_enabled"] = False
        clock.return_value = 180
        await rt.tick(now + timedelta(minutes=3))
        assert http.get.call_count == 3
        model.assert_not_awaited()
        send.assert_not_awaited()
    finally:
        await rt.close()


async def test_questions_can_read_the_previous_snapshot_during_a_refresh():
    entered, resume = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def slow_update():
        entered.set()
        await resume.wait()
        async with response([JOIN], etag='"new"') as reply:
            yield reply

    http = Mock()
    http.get.side_effect = [response([REPAIR], etag='"old"'), slow_update()]
    source = DocumentSource(http, pytest.fail)
    original = await source.load()
    update = asyncio.create_task(source.load(revalidate=True))
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            assert await source.load() is original
    finally:
        resume.set()
        await update
    assert await source.load() == [JOIN]


async def test_refresh_outcome_is_independent_of_wall_clock_order(clock, monkeypatch):
    monkeypatch.setattr(document_source, "time", Mock(side_effect=[100, 100, 90]))
    http = Mock()
    http.get.side_effect = [
        response([REPAIR], etag='"current"'),
        response(status=503),
        response(status=304),
    ]
    source = DocumentSource(http, Mock())
    first = await source.load()
    clock.return_value = 60
    assert await source.load(revalidate=True) is first
    assert source.report()["stale"]
    clock.return_value = 120
    assert await source.load(revalidate=True) is first
    assert not source.report()["stale"]
