import json
import time
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.runtime import Runtime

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


async def probe(bot, status):
    port = bot.config["push_api"]["port"]
    async with aiohttp.ClientSession() as client:
        async with client.get(f"http://127.0.0.1:{port}/healthz") as response:
            assert response.status == status
            body = await response.json()
            assert "private" not in str(body)
            assert "secret" not in str(body)
            return body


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
