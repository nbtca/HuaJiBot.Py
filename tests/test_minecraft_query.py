import asyncio

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as WebServer
from huaji_port.huaji.transports import MQClient


def roster(*kinds):
    return {
        "type": "active_clients_change",
        "data": {"clients": [{"headers": {"client-type": [k]}} for k in kinds]},
    }


def reply(key, name):
    return {
        "type": "get_player_list_response",
        "source": {"display_name": name},
        "data": {"request_id": key, "players": []},
    }


async def query(initial, respond, timeout=10):
    ready = asyncio.Event()

    async def receive(value):
        if value["type"] == "ready":
            ready.set()

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(initial)
        await ws.send_json({"type": "ready"})
        request = await ws.receive_json()
        await respond(ws, request["data"]["request_id"])
        await ws.receive()
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    async with WebServer(app) as server, aiohttp.ClientSession() as http:
        client = MQClient(http, {"address": str(server.make_url("/"))}, receive, print)
        task = asyncio.create_task(client.run())
        try:
            await asyncio.wait_for(ready.wait(), 3)
            return await client.query(timeout)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not client.pending


@pytest.mark.asyncio
async def test_returns_when_all_advertised_servers_reply():
    async def respond(ws, key):
        await ws.send_json(reply("wrong-id", "other"))
        await ws.send_json(reply(key, "A"))
        await asyncio.sleep(0.05)
        await ws.send_json(reply(key, "B"))

    async with asyncio.timeout(3):
        result = await query(roster("IM", "minecraft", "minecraft"), respond)
    assert [r["source"]["display_name"] for r in result] == ["A", "B"]


@pytest.mark.asyncio
async def test_mid_query_disconnect_keeps_the_original_collection_window():
    async def respond(ws, key):
        await ws.send_json(roster("IM", "minecraft"))
        await ws.send_json(reply(key, "A"))
        await asyncio.sleep(0.05)
        await ws.send_json(reply(key, "B"))

    result = await query(roster("IM", "minecraft", "minecraft"), respond, 0.3)
    assert [r["source"]["display_name"] for r in result] == ["A", "B"]


@pytest.mark.asyncio
async def test_unknown_client_keeps_late_replies():
    async def respond(ws, key):
        await ws.send_json(reply(key, "A"))
        await asyncio.sleep(0.05)
        await ws.send_json(reply(key, "B"))

    result = await query(roster("IM", "minecraft", "unknown"), respond, 0.3)
    assert [r["source"]["display_name"] for r in result] == ["A", "B"]


@pytest.mark.asyncio
async def test_invalid_or_repeated_source_does_not_replace_a_missing_server():
    async def respond(ws, key):
        await ws.send_json({**reply(key, "invalid"), "source": []})
        await ws.send_json(reply(key, "A"))
        await ws.send_json(reply(key, "A"))
        await asyncio.sleep(0.05)
        await ws.send_json(reply(key, "B"))

    result = await query(roster("IM", "minecraft", "minecraft"), respond, 0.3)
    assert result[-1]["source"]["display_name"] == "B"


@pytest.mark.asyncio
async def test_timeout_without_replies_returns_an_empty_list():
    async def respond(ws, key):
        await ws.send_json(reply("another-request", "A"))

    assert await query(roster("IM", "minecraft"), respond, 0.1) == []


@pytest.mark.asyncio
async def test_cancellation_frees_the_pending_request():
    started = asyncio.Event()

    async def respond(ws, key):
        started.set()

    task = asyncio.create_task(query(roster("IM", "minecraft"), respond))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
