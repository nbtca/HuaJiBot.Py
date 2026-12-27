import json
import time
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.transports import FeedStatus

ORIGIN = "bot:GroupMessage:secret"


def socket():
    return SimpleNamespace(
        _conn=SimpleNamespace(closed=False),
        _session={"session_id": "private", "shards": {"shard_count": 1}},
    )


@pytest.fixture
def gateway():
    return SimpleNamespace(_active_websockets=[socket()], is_shutting_down=False)


@pytest_asyncio.fixture
async def bot(tmp_path, gateway, unused_tcp_port):
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="qq_official"), client=gateway
    )
    cfg = normalize(
        {
            "allowed_sessions": [ORIGIN],
            "extensions_json": json.dumps(
                {"push_api": {"health_enabled": True, "port": unused_tcp_port}}
            ),
        }
    )
    runtime = Runtime(
        cfg, None, tmp_path, None, None, print, platform=lambda _: platform
    )
    await runtime.start_http()
    try:
        yield runtime
    finally:
        await runtime.close()


async def probe(bot, status, path="healthz"):
    port = bot.config["push_api"]["port"]
    async with aiohttp.ClientSession() as client:
        async with client.get(f"http://127.0.0.1:{port}/{path}") as response:
            assert response.status == status
            body = await response.json()
            assert "private" not in str(body)
            assert "secret" not in str(body)
            return body


@pytest.mark.asyncio
async def test_ready_requires_active_workers_but_ignores_business_failures(
    bot, gateway
):
    assert "workers_not_ready" in (await probe(bot, 503, "readyz"))["problems"]
    bot.enqueue("old", ORIGIN, "private")
    bot.store.retry("old:0", 3)
    bot.config["tickets_enabled"] = True
    await bot.start()
    assert "delivery_failed" in (await probe(bot, 503))["problems"]
    assert (await probe(bot, 200, "readyz"))["tickets_api"] == "v3"
    bot.config["tickets_url"] = "https://secret.invalid/private"
    assert (await probe(bot, 200, "readyz"))["tickets_api"] == "custom"
    gateway._active_websockets.clear()
    assert "qq_offline" in (await probe(bot, 503, "readyz"))["problems"]


@pytest.mark.asyncio
async def test_feed_alarms_respect_grace_period_and_recover(bot):
    status = FeedStatus()
    now = status.offline_since
    bot.config["calendar_enabled"] = True
    feed = SimpleNamespace(status=status, socket=None)
    bot.github_client = bot.nsq_consumer = feed
    bot.bridges.append(feed)
    assert not bot.health.report(now + 179)["problems"]
    report = bot.health.report(now + 601)
    assert set(report["problems"]) == {
        "github_offline",
        "minecraft_0_offline",
        "nsq_offline",
        "calendar_stale",
    }
    assert report["upstreams"]["github"]["offline_since"] == now
    feed.socket = SimpleNamespace(closed=False)
    status.connected(now + 610)
    bot.calendar.last_success_at = now + 610
    assert not bot.health.report(now + 641)["problems"]
    feed.socket.closed = True
    bot.health.report(now + 642)
    assert "github_offline" in bot.health.report(now + 822)["problems"]


@pytest.mark.asyncio
async def test_repeated_brief_connections_do_not_reset_grace_period(bot):
    status = FeedStatus()
    now = status.offline_since
    bot.nsq_consumer = SimpleNamespace(status=status)
    for elapsed in range(10, 200, 20):
        status.connected(now + elapsed)
        status.disconnected(now + elapsed + 1)
    assert "nsq_offline" in bot.health.report(now + 200)["problems"]
    status.connected(now + 210)
    assert not bot.health.report(now + 241)["problems"]
    status.disconnected(now + 242)
    assert not bot.health.report(now + 243)["problems"]


@pytest.mark.asyncio
async def test_queued_summary_checks_subscription_at_delivery(bot):
    bot.config["summary"].update(enabled=True, sessions=[ORIGIN])
    bot.enqueue("summary:2026-12-20:" + ORIGIN, ORIGIN, "private")
    bot.config["summary"]["sessions"] = []
    await bot.delivery_once()
    assert bot.store.counts() == {"cancelled": 1}


@pytest.mark.asyncio
async def test_missing_connection_and_unready_session_fail_closed(bot, gateway):
    assert not (await probe(bot, 200))["problems"]
    ws = gateway._active_websockets[0]
    ws._conn.closed = True
    assert "qq_offline" in (await probe(bot, 503))["problems"]
    ws._conn.closed = False
    ws._session["session_id"] = ""
    await probe(bot, 503)
    gateway._active_websockets.clear()
    await probe(bot, 503)


@pytest.mark.asyncio
async def test_health_alone_never_enables_push(bot):
    port = bot.config["push_api"]["port"]
    async with aiohttp.ClientSession() as client:
        async with client.post(f"http://127.0.0.1:{port}/push") as response:
            assert response.status == 404
        async with client.post(f"http://127.0.0.1:{port}/github") as response:
            assert response.status == 404


@pytest.mark.asyncio
async def test_reconnect_burst_clears_after_stability(bot, gateway):
    now = time.time()
    assert not bot.health.report(now)["problems"]
    gateway._active_websockets[:] = [socket()]
    assert not bot.health.report(now + 30)["problems"]
    gateway._active_websockets[:] = [socket()]
    bot.health.report(now + 60)
    gateway._active_websockets[:] = [socket()]
    assert "qq_reconnecting" in bot.health.report(now + 90)["problems"]
    assert not bot.health.report(now + 300)["problems"]


@pytest.mark.asyncio
async def test_silence_and_delivery_alarms_recover(bot):
    now = time.time()
    bot.health.last_inbound = now - 9 * 3600
    assert "qq_silent" in (await probe(bot, 503))["problems"]
    await bot.observe(ORIGIN, "user", "name", "message", "id", now, False)
    bot.enqueue("slow", ORIGIN, "private", due=now - 301)
    assert "queue_overdue" in (await probe(bot, 503))["problems"]
    bot.store.retry("slow:0", 3)
    assert "delivery_failed" in (await probe(bot, 503))["problems"]
    bot.store.finish("slow:0", "sent")
    await probe(bot, 200)


@pytest.mark.asyncio
async def test_scheduler_and_command_alarms_do_not_need_outgoing_messages(bot):
    from datetime import datetime, timedelta

    from huaji_port.huaji.services import TZ

    now = datetime.now(TZ)
    day = now.date() - timedelta(days=1)
    bot.health.last_command_error = now.timestamp()
    bot.config["summary"].update(enabled=True, scheduled=True, sessions=[ORIGIN])
    bot.store.set(f"summary:{day}:{ORIGIN}:retry", 0)
    assert (await probe(bot, 503))["problems"] == ["command_failed", "summary_failed"]
    bot.store.set(f"summary:{day}:{ORIGIN}:done", True)
    assert not bot.health.report(now.timestamp() + 301)["problems"]


def test_tls_diagnostics_expose_code_without_host_or_certificate():
    import ssl

    from huaji_port.huaji.transports import failure_kind

    cert = ssl.SSLCertVerificationError(1, "private hostname")
    cert.verify_code = 62
    error = aiohttp.ClientConnectorCertificateError(None, cert)
    assert failure_kind(error) == "ClientConnectorCertificateError (verify_code=62)"
    assert failure_kind(TimeoutError("private")) == "TimeoutError"
