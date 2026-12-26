import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji import services

pytestmark = pytest.mark.asyncio
URL = "https://example.invalid/"
ICS = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"


class Http:
    """Gate the response stream so tests can observe overlapping downloads."""

    def __init__(self):
        self.calls = []
        self.active = self.peak = 0
        self.started = asyncio.Queue()
        self.release = asyncio.Event()
        self.release.set()
        self.chunks = None
        self.raise_for_status = Mock()
        self.closed = False

    @asynccontextmanager
    async def get(self, url):
        async def iter_chunked(size):
            self.started.put_nowait(url)
            await self.release.wait()
            for chunk in self.chunks or (url.encode(),):
                yield chunk

        self.calls.append(url)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            yield SimpleNamespace(
                raise_for_status=self.raise_for_status,
                content=SimpleNamespace(iter_chunked=iter_chunked),
            )
        finally:
            self.active -= 1

    async def wait_started(self, count=1):
        async with asyncio.timeout(3):
            for _ in range(count):
                await self.started.get()

    async def close(self):
        assert not self.active and not self.closed
        self.closed = True


@pytest_asyncio.fixture
async def service(monkeypatch):
    monkeypatch.setattr(services.aiohttp, "ClientSession", lambda **kw: Http())
    service = services.Services({})
    await service.start()
    try:
        yield service
    finally:
        await service.close()


async def test_distinct_urls_overlap_with_a_limit_and_cache_hits_bypass_it(service):
    http = service.http
    await service.fetch(URL)
    await http.wait_started()
    http.release.clear()
    urls = [URL + str(i) for i in range(12)]
    batch = asyncio.gather(*(service.fetch(url, ttl=0) for url in urls * 2))
    try:
        await http.wait_started(8)
        async with asyncio.timeout(3):
            assert await service.fetch(URL) == URL.encode()
    finally:
        http.release.set()
    assert await batch == [url.encode() for url in urls * 2]
    assert http.peak == 8
    assert sorted(http.calls) == sorted([URL, *urls])


async def test_cancelling_first_waiter_keeps_shared_request_for_late_joiner(service):
    http = service.http
    http.release.clear()
    first = asyncio.create_task(service.fetch(URL))
    second = asyncio.create_task(service.fetch(URL))
    await http.wait_started()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    asyncio.get_running_loop().call_soon(http.release.set)
    assert await service.fetch(URL, ttl=0) == URL.encode()
    assert await second == URL.encode()
    assert http.calls == [URL]


async def test_last_waiter_cancellation_drains_active_and_queued_requests(service):
    http = service.http
    http.release.clear()
    urls = [URL + str(i) for i in range(12)]
    callers = [asyncio.create_task(service.fetch(url)) for url in urls * 2]
    await http.wait_started(8)
    for caller in callers:
        caller.cancel()
    async with asyncio.timeout(3):
        results = await asyncio.gather(*callers, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert not http.active and len(http.calls) == 8
    http.release.set()
    assert await service.fetch(urls[0]) == urls[0].encode()
    assert http.calls.count(urls[0]) == 2


async def test_shared_failure_allows_retry(service):
    http = service.http
    http.raise_for_status.side_effect = ConnectionError()
    errors = await asyncio.gather(
        service.fetch(URL), service.fetch(URL), return_exceptions=True
    )
    assert all(isinstance(error, ConnectionError) for error in errors)
    assert http.calls == [URL]
    http.raise_for_status.side_effect = None
    assert await service.fetch(URL) == URL.encode()
    assert http.calls == [URL, URL]


async def test_stream_limit_rejects_partial_data_and_accepts_exactly_2_mb(service):
    http = service.http
    boundary = (b"x" * 50_000,) * 40
    http.chunks = boundary + (b"x",)
    with pytest.raises(ValueError, match="2 MB"):
        await service.fetch(URL)
    http.chunks = boundary
    assert len(await service.fetch(URL)) == 2_000_000
    assert http.calls == [URL, URL]


async def test_close_drains_active_and_queued_downloads_and_allows_restart(service):
    http = service.http
    await service.start()
    assert service.http is http
    await service.fetch(URL)
    await http.wait_started()
    http.release.clear()
    batch = asyncio.gather(
        *(service.fetch(URL + str(i)) for i in range(12)), return_exceptions=True
    )
    await http.wait_started(8)
    async with asyncio.timeout(3):
        await asyncio.gather(service.close(), service.close())
        assert all(isinstance(result, asyncio.CancelledError) for result in await batch)
    assert http.closed and len(http.calls) == 9
    with pytest.raises(RuntimeError, match="服务未初始化"):
        await service.fetch(URL)
    await service.start()
    assert await service.fetch(URL) == URL.encode()
    assert service.http.calls == [URL]


async def test_cache_respects_each_ttl_and_only_evicts_least_recent_url(
    service, monkeypatch
):
    now = 0
    monkeypatch.setattr(services, "time", SimpleNamespace(monotonic=lambda: now))
    urls = [URL + str(i) for i in range(100)]
    for url in urls:
        await service.fetch(url)
    now = 60
    await service.fetch(urls[0], ttl=300)
    assert service.http.calls == urls
    await service.fetch(URL)
    assert list(service.cache) == [*urls[2:], urls[0], URL]
    await service.fetch(urls[0], ttl=60)
    assert service.http.calls == [*urls, URL, urls[0]]
    assert len(service.cache) == 100


async def test_cache_byte_budget_handles_refresh_and_oversized_entries(
    service, monkeypatch
):
    monkeypatch.setattr(services, "_CACHE_BYTES", 8)
    service.http.chunks = [b"1234"]
    await service.fetch(URL + "a")
    await service.fetch(URL + "b")
    await service.fetch(URL + "a", ttl=0)
    assert list(service.cache) == [URL + "b", URL + "a"]
    service.http.chunks = [b"12345"]
    await service.fetch(URL + "c")
    assert list(service.cache) == [URL + "c"]
    service.http.chunks = [b"123456789"]
    assert await service.fetch(URL + "too-large") == b"123456789"
    assert not service.cache


async def test_calendar_refresh_shares_download_and_changes_identity_once(
    service, monkeypatch
):
    now = 0
    monkeypatch.setattr(services, "time", SimpleNamespace(monotonic=lambda: now))
    service.config["calendar_url"] = URL
    http = service.http
    http.chunks = [ICS]
    first = await service.calendar_data()
    await http.wait_started()
    now += services.CALENDAR_REFRESH
    http.release.clear()
    refresh = asyncio.create_task(
        service.calendar_data(max_age=services.CALENDAR_REFRESH)
    )
    await http.wait_started()
    try:
        # Commands can still use the last good parse while the scheduler refreshes.
        async with asyncio.timeout(2):
            assert await service.calendar_data() is first
        others = asyncio.gather(
            service.calendar_data(max_age=0), service.fetch(URL, ttl=0)
        )
        await asyncio.sleep(0)
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    finally:
        http.release.set()
    second, raw = await others
    assert raw == ICS and http.calls == [URL, URL]
    assert second is not first
    assert await service.calendar_data(max_age=services.CALENDAR_REFRESH) is second


async def test_bad_calendar_refresh_keeps_previous_parse_and_retries(service):
    service.config.update(calendar_enabled=True, calendar_url=URL)
    service.http.chunks = [ICS]
    first = await service.calendar_data()
    service.http.chunks = [b"not a calendar"]
    with pytest.raises(ValueError):
        await service.calendar_data(max_age=0)
    assert await service.calendar_data() is first
    service.http.chunks = [ICS]
    assert await service.calendar_data(max_age=0) is not first
    assert service.http.calls == [URL] * 3


async def test_close_cancels_calendar_waiters_and_discards_parsed_data(service):
    service.config["calendar_url"] = URL
    http = service.http
    http.chunks = [ICS]
    await service.calendar_data()
    await http.wait_started()
    http.release.clear()
    refresh = asyncio.create_task(service.calendar_data(max_age=0))
    await http.wait_started()
    async with asyncio.timeout(2):
        await service.close()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    assert not service.inflight and not service.cache
    with pytest.raises(RuntimeError, match="服务未初始化"):
        await service.calendar_data()


async def test_bridge_and_snapshot_queries_skip_java_but_bad_snapshot_falls_back(
    service, monkeypatch
):
    target = {"name": "MC", "address": "mc.invalid", "player_snapshot": "players.json"}
    snapshot = Mock(side_effect=[[], ValueError("expired snapshot")])
    monkeypatch.setattr(services, "snapshot_players", snapshot)
    players = SimpleNamespace(online=1, sample=[SimpleNamespace(name="Alice")])
    status = AsyncMock(return_value=SimpleNamespace(players=players))
    lookup = AsyncMock(return_value=SimpleNamespace(async_status=status))
    monkeypatch.setattr(services.JavaServer, "async_lookup", lookup)
    bridge = [{"name": "Bob", "ping": 0, "world": "world"}]
    assert (
        await service.minecraft_status(target, bridge) == "MC 玩家列表：\nBob 0ms world"
    )
    snapshot.assert_not_called()
    assert await service.minecraft_status(target) == "MC 没有玩家在线！"
    lookup.assert_not_awaited()
    assert await service.minecraft_status(target) == (
        "MC：1 人在线\n玩家详情暂不可用（快照缺失、过期或无效）\n状态响应中的玩家样本：\nAlice"
    )
    lookup.assert_awaited_once_with("mc.invalid", timeout=5)
